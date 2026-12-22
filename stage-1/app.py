#!/usr/bin/env python3
"""Exposure - Stage 1 HTTP service.

Implements the specification using only the Python standard library.
State is stored in SQLite (WAL, synchronous=FULL) under DATA_DIR so that every
response already sent survives an abrupt kill (SIGKILL) and restart.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

# ---------------------------------------------------------------------------
# Constants and validation
# ---------------------------------------------------------------------------

VERSION_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
NONNEG_INT_RE = re.compile(r"0|[1-9][0-9]*")

EXPORT_FORMAT = "exposure-stage1-state"
EXPORT_VERSION = 1

ROLES = ("feed", "scanner", "ops")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def envelope(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}


def fail(code: str, message: str, status: int = 422) -> None:
    raise ApiError(status, code, message)


def is_int(value) -> bool:
    return type(value) is int


def require_object(value, what: str = "body") -> dict:
    if not isinstance(value, dict):
        fail("validation_failed", f"{what} must be a JSON object")
    return value


def check_keys(obj: dict, required: set, optional: frozenset = frozenset()) -> None:
    keys = set(obj.keys())
    missing = required - keys
    if missing:
        fail("validation_failed", f"missing field(s): {', '.join(sorted(missing))}")
    extra = keys - required - set(optional)
    if extra:
        fail("validation_failed", f"unknown field(s): {', '.join(sorted(extra))}")


def check_str(value, name: str) -> str:
    if not isinstance(value, str) or value == "":
        fail("validation_failed", f"{name} must be a non-empty string")
    return value


def check_int(value, name: str, minimum: int, maximum: int | None = None) -> int:
    if not is_int(value):
        fail("validation_failed", f"{name} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        fail("validation_failed", f"{name} is out of range")
    return value


def check_day(value, name: str = "day") -> int:
    return check_int(value, name, 0)


def check_package(value, name: str = "package") -> str:
    if not isinstance(value, str) or PACKAGE_RE.fullmatch(value) is None:
        fail("validation_failed", f"{name} is not a valid package name")
    return value


def check_id(value, name: str) -> str:
    if not isinstance(value, str) or ID_RE.fullmatch(value) is None:
        fail("validation_failed", f"{name} is not a valid id")
    return value


def check_version(value, name: str = "version") -> tuple[int, int, int]:
    if not isinstance(value, str):
        fail("validation_failed", f"{name} is not a valid version")
    m = VERSION_RE.fullmatch(value)
    if m is None:
        fail("validation_failed", f"{name} is not a valid version")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def check_windows(value) -> list[int]:
    if not isinstance(value, list) or len(value) == 0:
        fail("validation_failed", "windows must be a non-empty list")
    seen = set()
    out = []
    for item in value:
        if not is_int(item) or item < 0 or item > 6:
            fail("validation_failed", "windows entries must be integers from 0 to 6")
        if item in seen:
            fail("validation_failed", "windows entries must be distinct")
        seen.add(item)
        out.append(item)
    return out


def check_packages_list(value, what: str = "packages") -> list[dict]:
    if not isinstance(value, list):
        fail("validation_failed", f"{what} must be a list")
    return value


def parse_json_bytes(raw: bytes):
    if not raw:
        fail("validation_failed", "request body is required")
    try:
        text = raw.decode("utf-8")
        return json.loads(text)
    except (UnicodeDecodeError, ValueError):
        fail("validation_failed", "malformed JSON body")


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def fix_band(severity: int) -> int:
    if severity >= 90:
        return 7
    if severity >= 70:
        return 30
    if severity >= 40:
        return 90
    return 180


def in_ranges(ranges: list[dict], version: tuple[int, int, int]) -> bool:
    for r in ranges:
        intro = r.get("introduced")
        fixed = r.get("fixed")
        if intro is not None and version < version_tuple_cached(intro):
            continue
        if fixed is not None and version >= version_tuple_cached(fixed):
            continue
        return True
    return False


_VER_CACHE: dict[str, tuple[int, int, int]] = {}


def version_tuple_cached(s: str) -> tuple[int, int, int]:
    t = _VER_CACHE.get(s)
    if t is None:
        m = VERSION_RE.fullmatch(s)
        t = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if len(_VER_CACHE) < 50000:
            _VER_CACHE[s] = t
    return t


def validate_ranges(value) -> list[dict]:
    if not isinstance(value, list) or not (1 <= len(value) <= 10):
        fail("validation_failed", "ranges must hold 1 to 10 ranges")
    out = []
    for item in value:
        item = require_object(item, "range")
        check_keys(item, {"introduced", "fixed"})
        intro = item["introduced"]
        fixed = item["fixed"]
        if intro is not None:
            check_version(intro, "introduced")
        if fixed is not None:
            check_version(fixed, "fixed")
        if intro is not None and fixed is not None:
            if not (version_tuple_cached(intro) < version_tuple_cached(fixed)):
                fail("validation_failed", "introduced must be older than fixed")
        out.append({"introduced": intro, "fixed": fixed})
    return out


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


class Store:
    """SQLite-backed state. One connection guarded by the service lock."""

    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=OFF")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self._create_schema()

    def _create_schema(self) -> None:
        c = self.conn
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS teams(
                team_id TEXT PRIMARY KEY,
                token TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS roles(
                role TEXT PRIMARY KEY,
                token TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS token_history(
                token TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS token_events(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token TEXT NOT NULL,
                role TEXT,
                team_id TEXT,
                day INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deployments(
                deployment_id TEXT PRIMARY KEY,
                team_id TEXT NOT NULL,
                criticality INTEGER NOT NULL,
                windows TEXT NOT NULL,
                packages TEXT NOT NULL,
                last_scan_day INTEGER
            );
            CREATE TABLE IF NOT EXISTS releases(
                package TEXT NOT NULL,
                version TEXT NOT NULL,
                major INTEGER NOT NULL,
                minor INTEGER NOT NULL,
                patch INTEGER NOT NULL,
                day INTEGER NOT NULL,
                PRIMARY KEY(package, version)
            );
            CREATE INDEX IF NOT EXISTS ix_releases_pkg
                ON releases(package, major, minor, patch);
            CREATE TABLE IF NOT EXISTS advisories(
                advisory_id TEXT PRIMARY KEY,
                package TEXT NOT NULL,
                ranges TEXT NOT NULL,
                severity INTEGER NOT NULL,
                likelihood INTEGER NOT NULL,
                published_day INTEGER NOT NULL,
                exploited_day INTEGER
            );
            CREATE TABLE IF NOT EXISTS scans(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deployment_id TEXT NOT NULL,
                day INTEGER NOT NULL,
                packages TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS changes(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deployment_id TEXT NOT NULL,
                day INTEGER NOT NULL,
                criticality INTEGER,
                windows TEXT
            );
            CREATE TABLE IF NOT EXISTS exposures(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deployment_id TEXT NOT NULL,
                advisory_id TEXT NOT NULL,
                package TEXT NOT NULL,
                version TEXT NOT NULL,
                opened_day INTEGER NOT NULL,
                fix_by INTEGER NOT NULL,
                closed_day INTEGER
            );
            CREATE UNIQUE INDEX IF NOT EXISTS ux_open_exposure
                ON exposures(deployment_id, advisory_id) WHERE closed_day IS NULL;
            CREATE INDEX IF NOT EXISTS ix_exposures_open
                ON exposures(closed_day, deployment_id, advisory_id);
            CREATE TABLE IF NOT EXISTS plans(
                day INTEGER PRIMARY KEY,
                slots INTEGER NOT NULL,
                upgrades TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS idempotency(
                caller TEXT NOT NULL,
                key TEXT NOT NULL,
                path TEXT NOT NULL,
                body_hash TEXT NOT NULL,
                status INTEGER NOT NULL,
                response TEXT NOT NULL,
                PRIMARY KEY(caller, key)
            );
            """
        )
        row = c.execute("SELECT value FROM meta WHERE key='highest_day'").fetchone()
        if row is None:
            c.execute("INSERT INTO meta(key, value) VALUES('highest_day', '0')")

    # -- helpers --

    def highest_day(self) -> int:
        row = self.conn.execute("SELECT value FROM meta WHERE key='highest_day'").fetchone()
        return int(row["value"])

    def set_highest_day(self, day: int) -> None:
        self.conn.execute("UPDATE meta SET value=? WHERE key='highest_day'", (str(day),))

    def raise_highest(self, day: int) -> None:
        if day > self.highest_day():
            self.set_highest_day(day)

    def get_deployment(self, deployment_id: str):
        return self.conn.execute(
            "SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)
        ).fetchone()

    def get_advisory(self, advisory_id: str):
        return self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()

    def team_exists(self, team_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM teams WHERE team_id=?", (team_id,)
        ).fetchone() is not None


class Transaction:
    def __init__(self, store: Store):
        self.store = store

    def __enter__(self):
        self.store.conn.execute("BEGIN IMMEDIATE")
        return self.store.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.store.conn.execute("COMMIT")
        else:
            self.store.conn.execute("ROLLBACK")
        return False


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def deployment_json(row) -> dict:
    return {
        "deployment_id": row["deployment_id"],
        "team_id": row["team_id"],
        "criticality": row["criticality"],
        "windows": json.loads(row["windows"]),
        "packages": json.loads(row["packages"]),
        "last_scan_day": row["last_scan_day"],
    }


def advisory_json(row) -> dict:
    return {
        "advisory_id": row["advisory_id"],
        "package": row["package"],
        "ranges": json.loads(row["ranges"]),
        "severity": row["severity"],
        "likelihood": row["likelihood"],
        "published_day": row["published_day"],
        "exploited_day": row["exploited_day"],
    }


def release_json(row) -> dict:
    return {"package": row["package"], "version": row["version"], "day": row["day"]}


def exposure_json(row, highest_day: int) -> dict:
    return {
        "deployment_id": row["deployment_id"],
        "advisory_id": row["advisory_id"],
        "package": row["package"],
        "version": row["version"],
        "opened_day": row["opened_day"],
        "fix_by": row["fix_by"],
        "exploited": row["exploited_day"] is not None,
        "overdue": highest_day > row["fix_by"],
    }


def packages_list_to_map(packages: list[dict]) -> dict[str, str]:
    return {p["package"]: p["version"] for p in packages}


# ---------------------------------------------------------------------------
# Service logic
# ---------------------------------------------------------------------------


class Service:
    def __init__(self, store: Store):
        self.store = store
        self.lock = threading.RLock()

    # ---- authentication --------------------------------------------------

    def resolve_token(self, token: str):
        """Return (role, team_id) or None."""
        c = self.store.conn
        row = c.execute("SELECT role FROM roles WHERE token=?", (token,)).fetchone()
        if row is not None:
            return (row["role"], None)
        row = c.execute("SELECT team_id FROM teams WHERE token=?", (token,)).fetchone()
        if row is not None:
            return ("team", row["team_id"])
        return None

    # ---- reset -----------------------------------------------------------

    def handle_reset(self, body: dict) -> None:
        body = require_object(body)
        check_keys(body, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
        teams_raw = body["teams"]
        deps_raw = body["deployments"]
        if not isinstance(teams_raw, list):
            fail("validation_failed", "teams must be a list")
        if not isinstance(deps_raw, list):
            fail("validation_failed", "deployments must be a list")

        team_ids = set()
        tokens_seen = set()
        teams = []
        for rec in teams_raw:
            rec = require_object(rec, "team")
            check_keys(rec, {"team_id", "token"})
            tid = check_id(rec["team_id"], "team_id")
            tok = check_str(rec["token"], "token")
            if tid in team_ids:
                fail("validation_failed", "duplicate team_id")
            if tok in tokens_seen:
                fail("validation_failed", "duplicate token")
            team_ids.add(tid)
            tokens_seen.add(tok)
            teams.append((tid, tok))

        feed_token = check_str(body["feed_token"], "feed_token")
        scanner_token = check_str(body["scanner_token"], "scanner_token")
        ops_token = check_str(body["ops_token"], "ops_token")
        for tok in (feed_token, scanner_token, ops_token):
            if tok in tokens_seen:
                fail("validation_failed", "duplicate token")
            tokens_seen.add(tok)

        dep_ids = set()
        deps = []
        for rec in deps_raw:
            rec = require_object(rec, "deployment")
            check_keys(rec, {"deployment_id", "team_id", "criticality", "windows"})
            did = check_id(rec["deployment_id"], "deployment_id")
            tid = check_id(rec["team_id"], "team_id")
            crit = check_int(rec["criticality"], "criticality", 1, 5)
            windows = check_windows(rec["windows"])
            if did in dep_ids:
                fail("validation_failed", "duplicate deployment_id")
            if tid not in team_ids:
                fail("validation_failed", "deployment references unknown team")
            dep_ids.add(did)
            deps.append((did, tid, crit, json.dumps(windows), "[]", None))

        with Transaction(self.store) as c:
            for table in (
                "teams", "roles", "token_history", "token_events", "deployments",
                "releases", "advisories", "scans", "changes", "exposures", "plans",
                "idempotency",
            ):
                c.execute(f"DELETE FROM {table}")
            c.execute("UPDATE meta SET value='0' WHERE key='highest_day'")
            for tid, tok in teams:
                c.execute("INSERT INTO teams(team_id, token) VALUES(?, ?)", (tid, tok))
                c.execute("INSERT INTO token_history(token) VALUES(?)", (tok,))
            c.execute("INSERT INTO roles(role, token) VALUES('feed', ?)", (feed_token,))
            c.execute("INSERT INTO roles(role, token) VALUES('scanner', ?)", (scanner_token,))
            c.execute("INSERT INTO roles(role, token) VALUES('ops', ?)", (ops_token,))
            for tok in (feed_token, scanner_token, ops_token):
                c.execute("INSERT INTO token_history(token) VALUES(?)", (tok,))
            for dep in deps:
                c.execute(
                    "INSERT INTO deployments(deployment_id, team_id, criticality, windows, "
                    "packages, last_scan_day) VALUES(?, ?, ?, ?, ?, ?)",
                    dep,
                )
        _VER_CACHE.clear()

    # ---- export / import -------------------------------------------------

    def handle_export(self) -> dict:
        st = self.store
        c = st.conn
        payload = {
            "highest_day": st.highest_day(),
            "roles": {
                r["role"]: r["token"]
                for r in c.execute("SELECT role, token FROM roles ORDER BY role")
            },
            "teams": [
                {"team_id": r["team_id"], "token": r["token"]}
                for r in c.execute("SELECT team_id, token FROM teams ORDER BY team_id")
            ],
            "token_history": [
                r["token"] for r in c.execute("SELECT token FROM token_history ORDER BY token")
            ],
            "token_events": [
                {
                    "token": r["token"],
                    "role": r["role"],
                    "team_id": r["team_id"],
                    "day": r["day"],
                }
                for r in c.execute("SELECT * FROM token_events ORDER BY id")
            ],
            "deployments": [
                {
                    "deployment_id": r["deployment_id"],
                    "team_id": r["team_id"],
                    "criticality": r["criticality"],
                    "windows": json.loads(r["windows"]),
                    "packages": json.loads(r["packages"]),
                    "last_scan_day": r["last_scan_day"],
                }
                for r in c.execute("SELECT * FROM deployments ORDER BY deployment_id")
            ],
            "releases": [
                release_json(r)
                for r in c.execute(
                    "SELECT * FROM releases ORDER BY package, major, minor, patch"
                )
            ],
            "advisories": [
                advisory_json(r)
                for r in c.execute("SELECT * FROM advisories ORDER BY advisory_id")
            ],
            "scans": [
                {
                    "deployment_id": r["deployment_id"],
                    "day": r["day"],
                    "packages": json.loads(r["packages"]),
                }
                for r in c.execute("SELECT * FROM scans ORDER BY id")
            ],
            "changes": [
                {
                    "deployment_id": r["deployment_id"],
                    "day": r["day"],
                    "criticality": r["criticality"],
                    "windows": None if r["windows"] is None else json.loads(r["windows"]),
                }
                for r in c.execute("SELECT * FROM changes ORDER BY id")
            ],
            "exposures": [
                {
                    "deployment_id": r["deployment_id"],
                    "advisory_id": r["advisory_id"],
                    "package": r["package"],
                    "version": r["version"],
                    "opened_day": r["opened_day"],
                    "fix_by": r["fix_by"],
                    "closed_day": r["closed_day"],
                }
                for r in c.execute("SELECT * FROM exposures ORDER BY id")
            ],
            "plans": [
                {"day": r["day"], "slots": r["slots"], "upgrades": json.loads(r["upgrades"])}
                for r in c.execute("SELECT * FROM plans ORDER BY day")
            ],
            "idempotency": [
                {
                    "caller": r["caller"],
                    "key": r["key"],
                    "path": r["path"],
                    "body_hash": r["body_hash"],
                    "status": r["status"],
                    "response": json.loads(r["response"]),
                }
                for r in c.execute(
                    "SELECT * FROM idempotency ORDER BY caller, key"
                )
            ],
        }
        digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
        return {
            "format": EXPORT_FORMAT,
            "version": EXPORT_VERSION,
            "digest": digest,
            "payload": payload,
        }

    def handle_import(self, body) -> None:
        doc = require_object(body, "document")
        check_keys(doc, {"format", "version", "digest", "payload"})
        if doc["format"] != EXPORT_FORMAT or doc["version"] != EXPORT_VERSION:
            fail("validation_failed", "unrecognised export document")
        if not isinstance(doc["digest"], str):
            fail("validation_failed", "invalid digest")
        payload = require_object(doc["payload"], "payload")
        digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
        if digest != doc["digest"]:
            fail("validation_failed", "document digest does not match")

        try:
            clean = self._validate_export_payload(payload)
        except ApiError:
            raise
        except Exception as exc:  # defensive: malformed foreign documents
            fail("validation_failed", f"invalid export document: {exc}")

        with Transaction(self.store) as c:
            for table in (
                "teams", "roles", "token_history", "token_events", "deployments",
                "releases", "advisories", "scans", "changes", "exposures", "plans",
                "idempotency",
            ):
                c.execute(f"DELETE FROM {table}")
            c.execute(
                "UPDATE meta SET value=? WHERE key='highest_day'",
                (str(clean["highest_day"]),),
            )
            for role in ROLES:
                c.execute(
                    "INSERT INTO roles(role, token) VALUES(?, ?)",
                    (role, clean["roles"][role]),
                )
            for tid, tok in clean["teams"]:
                c.execute("INSERT INTO teams(team_id, token) VALUES(?, ?)", (tid, tok))
            for tok in clean["token_history"]:
                c.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (tok,))
            for ev in clean["token_events"]:
                c.execute(
                    "INSERT INTO token_events(token, role, team_id, day) VALUES(?, ?, ?, ?)",
                    ev,
                )
            for dep in clean["deployments"]:
                c.execute(
                    "INSERT INTO deployments(deployment_id, team_id, criticality, windows, "
                    "packages, last_scan_day) VALUES(?, ?, ?, ?, ?, ?)",
                    dep,
                )
            for rel in clean["releases"]:
                c.execute(
                    "INSERT INTO releases(package, version, major, minor, patch, day) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    rel,
                )
            for adv in clean["advisories"]:
                c.execute(
                    "INSERT INTO advisories(advisory_id, package, ranges, severity, "
                    "likelihood, published_day, exploited_day) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    adv,
                )
            for sc in clean["scans"]:
                c.execute(
                    "INSERT INTO scans(deployment_id, day, packages) VALUES(?, ?, ?)", sc
                )
            for ch in clean["changes"]:
                c.execute(
                    "INSERT INTO changes(deployment_id, day, criticality, windows) "
                    "VALUES(?, ?, ?, ?)",
                    ch,
                )
            for ex in clean["exposures"]:
                c.execute(
                    "INSERT INTO exposures(deployment_id, advisory_id, package, version, "
                    "opened_day, fix_by, closed_day) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    ex,
                )
            for pl in clean["plans"]:
                c.execute(
                    "INSERT INTO plans(day, slots, upgrades) VALUES(?, ?, ?)", pl
                )
            for idem in clean["idempotency"]:
                c.execute(
                    "INSERT INTO idempotency(caller, key, path, body_hash, status, response) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    idem,
                )
        _VER_CACHE.clear()

    def _validate_export_payload(self, payload: dict) -> dict:
        check_keys(
            payload,
            {
                "highest_day", "roles", "teams", "token_history", "token_events",
                "deployments", "releases", "advisories", "scans", "changes",
                "exposures", "plans", "idempotency",
            },
        )
        highest_day = check_int(payload["highest_day"], "highest_day", 0)

        roles_raw = require_object(payload["roles"], "roles")
        check_keys(roles_raw, set(ROLES))
        roles = {r: check_str(roles_raw[r], f"{r}_token") for r in ROLES}

        teams_raw = payload["teams"]
        if not isinstance(teams_raw, list):
            fail("validation_failed", "teams must be a list")
        team_ids = set()
        all_current_tokens = set(roles.values())
        teams = []
        for rec in teams_raw:
            rec = require_object(rec, "team")
            check_keys(rec, {"team_id", "token"})
            tid = check_id(rec["team_id"], "team_id")
            tok = check_str(rec["token"], "token")
            if tid in team_ids or tok in all_current_tokens:
                fail("validation_failed", "duplicate team/token")
            team_ids.add(tid)
            all_current_tokens.add(tok)
            teams.append((tid, tok))

        th = payload["token_history"]
        if not isinstance(th, list):
            fail("validation_failed", "token_history must be a list")
        token_history = []
        seen_hist = set()
        for tok in th:
            check_str(tok, "token")
            if tok in seen_hist:
                fail("validation_failed", "duplicate token_history entry")
            seen_hist.add(tok)
            token_history.append(tok)
        if not all_current_tokens <= seen_hist:
            fail("validation_failed", "current tokens missing from token_history")

        te_raw = payload["token_events"]
        if not isinstance(te_raw, list):
            fail("validation_failed", "token_events must be a list")
        token_events = []
        for rec in te_raw:
            rec = require_object(rec, "token_event")
            check_keys(rec, {"token", "role", "team_id", "day"})
            tok = check_str(rec["token"], "token")
            day = check_day(rec["day"])
            role = rec["role"]
            tid = rec["team_id"]
            if role is not None:
                if role not in ("feed", "scanner"):
                    fail("validation_failed", "invalid token_event role")
                if tid is not None:
                    fail("validation_failed", "token_event cannot name both role and team")
            else:
                if tid is None:
                    fail("validation_failed", "token_event needs role or team_id")
                check_id(tid, "team_id")
                if tid not in team_ids:
                    fail("validation_failed", "token_event references unknown team")
            token_events.append((tok, role, tid, day))

        releases = []
        rel_keys = set()
        rel_raw = payload["releases"]
        if not isinstance(rel_raw, list):
            fail("validation_failed", "releases must be a list")
        for rec in rel_raw:
            rec = require_object(rec, "release")
            check_keys(rec, {"package", "version", "day"})
            pkg = check_package(rec["package"])
            ver = rec["version"]
            vt = check_version(ver)
            day = check_day(rec["day"])
            if (pkg, ver) in rel_keys:
                fail("validation_failed", "duplicate release in export")
            rel_keys.add((pkg, ver))
            releases.append((pkg, ver, vt[0], vt[1], vt[2], day))

        advisories = []
        adv_map = {}
        adv_raw = payload["advisories"]
        if not isinstance(adv_raw, list):
            fail("validation_failed", "advisories must be a list")
        for rec in adv_raw:
            rec = require_object(rec, "advisory")
            check_keys(
                rec,
                {"advisory_id", "package", "ranges", "severity", "likelihood",
                 "published_day", "exploited_day"},
            )
            aid = check_id(rec["advisory_id"], "advisory_id")
            if aid in adv_map:
                fail("validation_failed", "duplicate advisory_id in export")
            pkg = check_package(rec["package"])
            ranges = validate_ranges(rec["ranges"])
            severity = check_int(rec["severity"], "severity", 0, 100)
            likelihood = check_int(rec["likelihood"], "likelihood", 0, 1000)
            published_day = check_day(rec["published_day"])
            exploited_day = rec["exploited_day"]
            if exploited_day is not None:
                exploited_day = check_day(exploited_day)
            adv_map[aid] = {
                "package": pkg,
                "ranges": ranges,
                "severity": severity,
                "exploited_day": exploited_day,
            }
            advisories.append((
                aid, pkg, json.dumps(ranges), severity, likelihood,
                published_day, exploited_day,
            ))

        deps_raw = payload["deployments"]
        if not isinstance(deps_raw, list):
            fail("validation_failed", "deployments must be a list")
        dep_ids = set()
        deployments = []
        for rec in deps_raw:
            rec = require_object(rec, "deployment")
            check_keys(
                rec,
                {"deployment_id", "team_id", "criticality", "windows", "packages",
                 "last_scan_day"},
            )
            did = check_id(rec["deployment_id"], "deployment_id")
            if did in dep_ids:
                fail("validation_failed", "duplicate deployment_id in export")
            tid = check_id(rec["team_id"], "team_id")
            if tid not in team_ids:
                fail("validation_failed", "deployment references unknown team")
            crit = check_int(rec["criticality"], "criticality", 1, 5)
            windows = check_windows(rec["windows"])
            packages = self._validate_export_packages(rec["packages"], rel_keys)
            lsd = rec["last_scan_day"]
            if lsd is not None:
                lsd = check_day(lsd, "last_scan_day")
            if packages and lsd is None:
                fail("validation_failed", "deployment with packages needs last_scan_day")
            dep_ids.add(did)
            deployments.append((did, tid, crit, json.dumps(windows), json.dumps(packages), lsd))

        scans = []
        sc_raw = payload["scans"]
        if not isinstance(sc_raw, list):
            fail("validation_failed", "scans must be a list")
        for rec in sc_raw:
            rec = require_object(rec, "scan")
            check_keys(rec, {"deployment_id", "day", "packages"})
            did = check_id(rec["deployment_id"], "deployment_id")
            if did not in dep_ids:
                fail("validation_failed", "scan references unknown deployment")
            day = check_day(rec["day"])
            packages = self._validate_export_packages(rec["packages"], rel_keys)
            scans.append((did, day, json.dumps(packages)))

        changes = []
        ch_raw = payload["changes"]
        if not isinstance(ch_raw, list):
            fail("validation_failed", "changes must be a list")
        for rec in ch_raw:
            rec = require_object(rec, "change")
            check_keys(rec, {"deployment_id", "day", "criticality", "windows"})
            did = check_id(rec["deployment_id"], "deployment_id")
            if did not in dep_ids:
                fail("validation_failed", "change references unknown deployment")
            day = check_day(rec["day"])
            crit = rec["criticality"]
            windows = rec["windows"]
            if crit is None and windows is None:
                fail("validation_failed", "change needs criticality or windows")
            if crit is not None:
                crit = check_int(crit, "criticality", 1, 5)
            if windows is not None:
                windows = check_windows(windows)
                windows = json.dumps(windows)
            changes.append((did, day, crit, windows))

        exposures = []
        ex_raw = payload["exposures"]
        if not isinstance(ex_raw, list):
            fail("validation_failed", "exposures must be a list")
        open_pairs = set()
        for rec in ex_raw:
            rec = require_object(rec, "exposure")
            check_keys(
                rec,
                {"deployment_id", "advisory_id", "package", "version",
                 "opened_day", "fix_by", "closed_day"},
            )
            did = check_id(rec["deployment_id"], "deployment_id")
            aid = check_id(rec["advisory_id"], "advisory_id")
            if did not in dep_ids or aid not in adv_map:
                fail("validation_failed", "exposure references unknown id")
            pkg = check_package(rec["package"])
            if pkg != adv_map[aid]["package"]:
                fail("validation_failed", "exposure package does not match advisory")
            ver = rec["version"]
            check_version(ver)
            opened_day = check_day(rec["opened_day"])
            fix_by = check_day(rec["fix_by"])
            closed_day = rec["closed_day"]
            if closed_day is not None:
                closed_day = check_day(closed_day)
            if closed_day is None:
                if (did, aid) in open_pairs:
                    fail("validation_failed", "duplicate open exposure in export")
                open_pairs.add((did, aid))
            exposures.append((did, aid, pkg, ver, opened_day, fix_by, closed_day))

        plans = []
        plan_days = set()
        pl_raw = payload["plans"]
        if not isinstance(pl_raw, list):
            fail("validation_failed", "plans must be a list")
        for rec in pl_raw:
            rec = require_object(rec, "plan")
            check_keys(rec, {"day", "slots", "upgrades"})
            day = check_day(rec["day"])
            if day in plan_days:
                fail("validation_failed", "duplicate plan day in export")
            plan_days.add(day)
            slots = check_int(rec["slots"], "slots", 0, 1000)
            ups_raw = rec["upgrades"]
            if not isinstance(ups_raw, list):
                fail("validation_failed", "upgrades must be a list")
            if len(ups_raw) > slots:
                fail("validation_failed", "plan exceeds slots")
            ups = []
            seen_up = set()
            for up in ups_raw:
                up = require_object(up, "upgrade")
                check_keys(up, {"deployment_id", "package", "version"})
                did = check_id(up["deployment_id"], "deployment_id")
                if did not in dep_ids:
                    fail("validation_failed", "upgrade references unknown deployment")
                pkg = check_package(up["package"])
                ver = up["version"]
                vt = check_version(ver)
                if (pkg, ver) not in rel_keys:
                    fail("validation_failed", "upgrade references unreleased version")
                if (did, pkg) in seen_up:
                    fail("validation_failed", "duplicate deployment/package in plan")
                seen_up.add((did, pkg))
                ups.append({"deployment_id": did, "package": pkg, "version": ver})
            plans.append((day, slots, json.dumps(ups)))

        idempotency = []
        idem_raw = payload["idempotency"]
        if not isinstance(idem_raw, list):
            fail("validation_failed", "idempotency must be a list")
        seen_idem = set()
        for rec in idem_raw:
            rec = require_object(rec, "idempotency record")
            check_keys(rec, {"caller", "key", "path", "body_hash", "status", "response"})
            caller = check_str(rec["caller"], "caller")
            key = check_str(rec["key"], "key")
            path = check_str(rec["path"], "path")
            body_hash = check_str(rec["body_hash"], "body_hash")
            status = check_int(rec["status"], "status", 100, 599)
            response = require_object(rec["response"], "response")
            if (caller, key) in seen_idem:
                fail("validation_failed", "duplicate idempotency record in export")
            seen_idem.add((caller, key))
            idempotency.append((
                caller, key, path, body_hash, status, canonical_json(response)
            ))

        # All stored event days must not exceed highest_day.
        for rel in releases:
            if rel[5] > highest_day:
                fail("validation_failed", "release day exceeds highest_day")
        for adv in advisories:
            if adv[5] > highest_day:
                fail("validation_failed", "advisory day exceeds highest_day")
            if adv[6] is not None and adv[6] > highest_day:
                fail("validation_failed", "exploited day exceeds highest_day")
        for dep in deployments:
            if dep[5] is not None and dep[5] > highest_day:
                fail("validation_failed", "last_scan_day exceeds highest_day")
        for sc in scans:
            if sc[1] > highest_day:
                fail("validation_failed", "scan day exceeds highest_day")
        for ch in changes:
            if ch[1] > highest_day:
                fail("validation_failed", "change day exceeds highest_day")
        for ex in exposures:
            if ex[4] > highest_day:
                fail("validation_failed", "exposure day exceeds highest_day")
            if ex[6] is not None and ex[6] > highest_day:
                fail("validation_failed", "exposure close day exceeds highest_day")
        for pl in plans:
            if pl[0] > highest_day:
                fail("validation_failed", "plan day exceeds highest_day")

        return {
            "highest_day": highest_day,
            "roles": roles,
            "teams": teams,
            "token_history": token_history,
            "token_events": token_events,
            "deployments": deployments,
            "releases": releases,
            "advisories": advisories,
            "scans": scans,
            "changes": changes,
            "exposures": exposures,
            "plans": plans,
            "idempotency": idempotency,
        }

    def _validate_export_packages(self, value, rel_keys) -> list[dict]:
        if not isinstance(value, list):
            fail("validation_failed", "packages must be a list")
        seen = set()
        out = []
        for item in value:
            item = require_object(item, "package entry")
            check_keys(item, {"package", "version"})
            pkg = check_package(item["package"])
            ver = item["version"]
            check_version(ver)
            if pkg in seen:
                fail("validation_failed", "duplicate package in list")
            if (pkg, ver) not in rel_keys:
                fail("validation_failed", "package/version references unknown release")
            seen.add(pkg)
            out.append({"package": pkg, "version": ver})
        out.sort(key=lambda p: p["package"])
        return out

    # ---- idempotent wrapper ---------------------------------------------

    def run_idempotent(self, caller: str, method_path: str, headers, body: dict,
                       action):
        key = headers.get("Idempotency-Key")
        if key is None or not (1 <= len(key) <= 200):
            fail("validation_failed", "Idempotency-Key header must be 1 to 200 characters")
        body_hash = hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()
        c = self.store.conn
        row = c.execute(
            "SELECT * FROM idempotency WHERE caller=? AND key=?", (caller, key)
        ).fetchone()
        if row is not None:
            if row["path"] != method_path or row["body_hash"] != body_hash:
                fail("idempotency_key_reuse",
                     "Idempotency-Key was used with a different body or path", 409)
            return row["status"], json.loads(row["response"])

        with Transaction(self.store) as conn:
            try:
                status, response = action(conn)
            except ApiError as exc:
                status, response = exc.status, exc.envelope()
            conn.execute(
                "INSERT INTO idempotency(caller, key, path, body_hash, status, response) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (caller, key, method_path, body_hash, status, canonical_json(response)),
            )
        return status, response

    def check_stale(self, day: int) -> None:
        if day < self.store.highest_day():
            fail("stale_time", "day is lower than a previously accepted day", 409)

    # ---- tokens ----------------------------------------------------------

    def post_tokens(self, caller, headers, body, raw_action_ctx) -> tuple[int, dict]:
        body = require_object(body)
        has_role = "role" in body
        has_team = "team_id" in body
        if has_role == has_team:
            fail("validation_failed", "body must name exactly one of role or team_id")
        if has_role:
            check_keys(body, {"role", "token", "day"})
            role_value = body["role"]
            if role_value not in ("feed", "scanner"):
                fail("validation_failed", "role must be feed or scanner")
            target = ("role", role_value)
        else:
            check_keys(body, {"team_id", "token", "day"})
            tid = check_id(body["team_id"], "team_id")
            target = ("team", tid)
        token = check_str(body["token"], "token")
        day = check_day(body["day"])

        def action(conn):
            self.check_stale(day)
            if target[0] == "team" and not self.store.team_exists(target[1]):
                fail("not_found", "unknown team", 404)
            st = self.store
            if conn.execute(
                "SELECT 1 FROM token_history WHERE token=?", (token,)
            ).fetchone() is not None:
                fail("token_taken", "token has already been held by a caller", 409)
            conn.execute("INSERT INTO token_history(token) VALUES(?)", (token,))
            if target[0] == "role":
                conn.execute("UPDATE roles SET token=? WHERE role=?", (token, target[1]))
                conn.execute(
                    "INSERT INTO token_events(token, role, day) VALUES(?, ?, ?)",
                    (token, target[1], day),
                )
                response = {"token": {"role": target[1], "day": day}}
            else:
                conn.execute(
                    "UPDATE teams SET token=? WHERE team_id=?", (token, target[1])
                )
                conn.execute(
                    "INSERT INTO token_events(token, team_id, day) VALUES(?, ?, ?)",
                    (token, target[1], day),
                )
                response = {"token": {"team_id": target[1], "day": day}}
            st.raise_highest(day)
            return 200, response

        return self.run_idempotent(caller, "/tokens", headers, body, action)

    # ---- releases --------------------------------------------------------

    def post_releases(self, caller, headers, body) -> tuple[int, dict]:
        body = require_object(body)
        check_keys(body, {"package", "version", "day"})
        pkg = check_package(body["package"])
        ver = body["version"]
        vt = check_version(ver)
        day = check_day(body["day"])

        def action(conn):
            self.check_stale(day)
            exists = conn.execute(
                "SELECT 1 FROM releases WHERE package=? AND version=?", (pkg, ver)
            ).fetchone()
            if exists is not None:
                fail("already_released", "this package version is already released", 409)
            conn.execute(
                "INSERT INTO releases(package, version, major, minor, patch, day) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (pkg, ver, vt[0], vt[1], vt[2], day),
            )
            self.store.raise_highest(day)
            return 201, {"release": {"package": pkg, "version": ver, "day": day}}

        return self.run_idempotent(caller, "/releases", headers, body, action)

    # ---- advisories ------------------------------------------------------

    def post_advisories(self, caller, headers, body) -> tuple[int, dict]:
        body = require_object(body)
        check_keys(
            body,
            {"advisory_id", "package", "ranges", "severity", "likelihood", "day"},
        )
        aid = check_id(body["advisory_id"], "advisory_id")
        pkg = check_package(body["package"])
        ranges = validate_ranges(body["ranges"])
        severity = check_int(body["severity"], "severity", 0, 100)
        likelihood = check_int(body["likelihood"], "likelihood", 0, 1000)
        day = check_day(body["day"])

        def action(conn):
            self.check_stale(day)
            if conn.execute(
                "SELECT 1 FROM advisories WHERE advisory_id=?", (aid,)
            ).fetchone() is not None:
                fail("already_exists", "this advisory_id already exists", 409)
            conn.execute(
                "INSERT INTO advisories(advisory_id, package, ranges, severity, likelihood, "
                "published_day, exploited_day) VALUES(?, ?, ?, ?, ?, ?, NULL)",
                (aid, pkg, json.dumps(ranges), severity, likelihood, day),
            )
            # Open exposures for deployments currently running an affected version.
            band = fix_band(severity)
            for dep in conn.execute(
                "SELECT deployment_id, packages FROM deployments"
            ).fetchall():
                pkgs = json.loads(dep["packages"])
                for entry in pkgs:
                    if entry["package"] == pkg:
                        if in_ranges(ranges, version_tuple_cached(entry["version"])):
                            conn.execute(
                                "INSERT INTO exposures(deployment_id, advisory_id, package, "
                                "version, opened_day, fix_by, closed_day) "
                                "VALUES(?, ?, ?, ?, ?, ?, NULL)",
                                (dep["deployment_id"], aid, pkg, entry["version"], day,
                                 day + band),
                            )
                        break
            self.store.raise_highest(day)
            row = self.store.get_advisory(aid)
            return 201, {"advisory": advisory_json(row)}

        return self.run_idempotent(caller, "/advisories", headers, body, action)

    def post_exploited(self, caller, advisory_id: str, headers, body) -> tuple[int, dict]:
        body = require_object(body)
        check_keys(body, {"day"})
        day = check_day(body["day"])

        def action(conn):
            self.check_stale(day)
            row = self.store.get_advisory(advisory_id)
            if row is None:
                fail("not_found", "unknown advisory", 404)
            if row["exploited_day"] is not None:
                fail("already_exploited", "this advisory is already flagged", 409)
            conn.execute(
                "UPDATE advisories SET exploited_day=? WHERE advisory_id=?",
                (day, advisory_id),
            )
            self.store.raise_highest(day)
            return 200, {"advisory": advisory_json(self.store.get_advisory(advisory_id))}

        return self.run_idempotent(
            caller, f"/advisories/{advisory_id}/exploited", headers, body, action
        )

    def get_advisory(self, advisory_id: str) -> dict:
        row = self.store.get_advisory(advisory_id)
        if row is None:
            fail("not_found", "unknown advisory", 404)
        return {"advisory": advisory_json(row)}

    # ---- deployments and scans -------------------------------------------

    def post_scan(self, caller, deployment_id: str, headers, body) -> tuple[int, dict]:
        body = require_object(body)
        check_keys(body, {"day", "packages"})
        day = check_day(body["day"])
        packages_raw = check_packages_list(body["packages"])
        packages = []
        seen = set()
        for item in packages_raw:
            item = require_object(item, "package entry")
            check_keys(item, {"package", "version"})
            pkg = check_package(item["package"])
            ver = item["version"]
            check_version(ver)
            if pkg in seen:
                fail("validation_failed", "a package is listed more than once")
            seen.add(pkg)
            packages.append({"package": pkg, "version": ver})
        packages.sort(key=lambda p: p["package"])

        def action(conn):
            self.check_stale(day)
            dep = self.store.get_deployment(deployment_id)
            if dep is None:
                fail("not_found", "unknown deployment", 404)
            for entry in packages:
                rel = conn.execute(
                    "SELECT 1 FROM releases WHERE package=? AND version=?",
                    (entry["package"], entry["version"]),
                ).fetchone()
                if rel is None:
                    fail("unknown_release",
                         f"no release for {entry['package']} {entry['version']}", 409)
            new_map = packages_list_to_map(packages)

            open_rows = conn.execute(
                "SELECT e.*, a.ranges FROM exposures e JOIN advisories a "
                "ON a.advisory_id=e.advisory_id "
                "WHERE e.deployment_id=? AND e.closed_day IS NULL",
                (deployment_id,),
            ).fetchall()
            for ex in open_rows:
                adv_ranges = json.loads(ex["ranges"])
                new_ver = new_map.get(ex["package"])
                if new_ver is None or not in_ranges(
                    adv_ranges, version_tuple_cached(new_ver)
                ):
                    conn.execute(
                        "UPDATE exposures SET closed_day=? WHERE id=?",
                        (day, ex["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE exposures SET version=? WHERE id=?",
                        (new_ver, ex["id"]),
                    )

            for entry in packages:
                pkg, ver = entry["package"], entry["version"]
                vt = version_tuple_cached(ver)
                adv_rows = conn.execute(
                    "SELECT * FROM advisories WHERE package=? AND published_day<=?",
                    (pkg, day),
                ).fetchall()
                for adv in adv_rows:
                    adv_ranges = json.loads(adv["ranges"])
                    if not in_ranges(adv_ranges, vt):
                        continue
                    exists = conn.execute(
                        "SELECT 1 FROM exposures WHERE deployment_id=? AND advisory_id=? "
                        "AND closed_day IS NULL",
                        (deployment_id, adv["advisory_id"]),
                    ).fetchone()
                    if exists is None:
                        conn.execute(
                            "INSERT INTO exposures(deployment_id, advisory_id, package, "
                            "version, opened_day, fix_by, closed_day) "
                            "VALUES(?, ?, ?, ?, ?, ?, NULL)",
                            (deployment_id, adv["advisory_id"], pkg, ver, day,
                             day + fix_band(adv["severity"])),
                        )

            conn.execute(
                "UPDATE deployments SET packages=?, last_scan_day=? WHERE deployment_id=?",
                (json.dumps(packages), day, deployment_id),
            )
            conn.execute(
                "INSERT INTO scans(deployment_id, day, packages) VALUES(?, ?, ?)",
                (deployment_id, day, json.dumps(packages)),
            )
            self.store.raise_highest(day)
            row = self.store.get_deployment(deployment_id)
            return 200, {"deployment": deployment_json(row)}

        return self.run_idempotent(
            caller, f"/deployments/{deployment_id}/scans", headers, body, action
        )

    def post_changes(self, caller, deployment_id: str, headers, body) -> tuple[int, dict]:
        body = require_object(body)
        optional = frozenset({"criticality", "windows"})
        check_keys(body, {"day"}, optional)
        if "criticality" not in body and "windows" not in body:
            fail("validation_failed", "a change must carry criticality or windows")
        day = check_day(body["day"])
        crit = None
        windows = None
        if "criticality" in body:
            crit = check_int(body["criticality"], "criticality", 1, 5)
        if "windows" in body:
            windows = check_windows(body["windows"])

        def action(conn):
            self.check_stale(day)
            dep = self.store.get_deployment(deployment_id)
            if dep is None:
                fail("not_found", "unknown deployment", 404)
            new_crit = dep["criticality"] if crit is None else crit
            new_windows = dep["windows"] if windows is None else json.dumps(windows)
            conn.execute(
                "UPDATE deployments SET criticality=?, windows=? WHERE deployment_id=?",
                (new_crit, new_windows, deployment_id),
            )
            conn.execute(
                "INSERT INTO changes(deployment_id, day, criticality, windows) "
                "VALUES(?, ?, ?, ?)",
                (deployment_id, day, crit, None if windows is None else json.dumps(windows)),
            )
            self.store.raise_highest(day)
            row = self.store.get_deployment(deployment_id)
            return 200, {"deployment": deployment_json(row)}

        return self.run_idempotent(
            caller, f"/deployments/{deployment_id}/changes", headers, body, action
        )

    def get_deployment(self, deployment_id: str) -> dict:
        row = self.store.get_deployment(deployment_id)
        if row is None:
            fail("not_found", "unknown deployment", 404)
        return {"deployment": deployment_json(row)}

    # ---- exposures -------------------------------------------------------

    def get_exposures(self, role: str, team_id: str | None, query: dict) -> dict:
        def single(name: str):
            vals = query.get(name)
            if vals is None:
                return None
            if len(vals) != 1:
                fail("validation_failed", f"{name} must appear once")
            return vals[0]

        dep_filter = single("deployment_id")
        limit_raw = single("limit")
        after_raw = single("after")

        if dep_filter is not None:
            check_id(dep_filter, "deployment_id")
        limit = 100
        if limit_raw is not None:
            if NONNEG_INT_RE.fullmatch(limit_raw) is None:
                fail("validation_failed", "limit must be an integer from 1 to 500")
            limit = int(limit_raw)
            if limit < 1 or limit > 500:
                fail("validation_failed", "limit must be an integer from 1 to 500")
        after = None
        if after_raw is not None:
            parts = after_raw.split("/")
            if len(parts) != 2:
                fail("validation_failed", "after must be two ids joined by /")
            check_id(parts[0], "after deployment_id")
            check_id(parts[1], "after advisory_id")
            after = (parts[0], parts[1])

        c = self.store.conn
        if dep_filter is not None:
            dep = self.store.get_deployment(dep_filter)
            if dep is None:
                fail("not_found", "unknown deployment", 404)
            if role == "team" and dep["team_id"] != team_id:
                fail("not_found", "unknown deployment", 404)

        where = ["e.closed_day IS NULL"]
        params: list = []
        if role == "team":
            where.append("d.team_id=?")
            params.append(team_id)
        if dep_filter is not None:
            where.append("e.deployment_id=?")
            params.append(dep_filter)
        if after is not None:
            where.append(
                "(e.deployment_id>? OR (e.deployment_id=? AND e.advisory_id>?))"
            )
            params.extend([after[0], after[0], after[1]])
        sql = (
            "SELECT e.*, a.exploited_day FROM exposures e "
            "JOIN advisories a ON a.advisory_id=e.advisory_id "
            "JOIN deployments d ON d.deployment_id=e.deployment_id "
            "WHERE " + " AND ".join(where) +
            " ORDER BY e.deployment_id, e.advisory_id LIMIT ?"
        )
        params.append(limit + 1)
        rows = c.execute(sql, params).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        highest = self.store.highest_day()
        return {
            "exposures": [exposure_json(r, highest) for r in rows],
            "has_more": has_more,
        }

    def get_summary(self) -> dict:
        c = self.store.conn
        day = self.store.highest_day()
        rows = c.execute(
            "SELECT e.*, a.severity, a.exploited_day, d.criticality "
            "FROM exposures e "
            "JOIN advisories a ON a.advisory_id=e.advisory_id "
            "JOIN deployments d ON d.deployment_id=e.deployment_id "
            "WHERE e.closed_day IS NULL"
        ).fetchall()
        open_count = len(rows)
        overdue = 0
        exploited_open = 0
        risk = 0
        for r in rows:
            exploited = r["exploited_day"] is not None
            if exploited:
                exploited_open += 1
            is_overdue = day > r["fix_by"]
            if is_overdue:
                overdue += 1
            weight = r["criticality"] * r["severity"]
            if exploited and r["exploited_day"] <= day:
                weight *= 10
            if is_overdue:
                weight *= 5
            risk += weight
        return {
            "day": day,
            "open_exposures": open_count,
            "overdue": overdue,
            "exploited_open": exploited_open,
            "risk": risk,
        }

    # ---- plans -----------------------------------------------------------

    def post_plans(self, caller, headers, body) -> tuple[int, dict]:
        body = require_object(body)
        check_keys(body, {"day", "slots"})
        day = check_day(body["day"])
        slots = check_int(body["slots"], "slots", 0, 1000)

        def action(conn):
            self.check_stale(day)
            if conn.execute("SELECT 1 FROM plans WHERE day=?", (day,)).fetchone() is not None:
                fail("already_planned", "a plan for this day already exists", 409)

            # Current deployment state (values as of `day`).
            deps = {}
            for row in conn.execute("SELECT * FROM deployments").fetchall():
                deps[row["deployment_id"]] = {
                    "criticality": row["criticality"],
                    "windows": set(json.loads(row["windows"])),
                    "packages": packages_list_to_map(json.loads(row["packages"])),
                }

            # Current open exposures joined with advisory information.
            ex_rows = conn.execute(
                "SELECT e.*, a.severity, a.ranges, a.exploited_day "
                "FROM exposures e JOIN advisories a ON a.advisory_id=e.advisory_id "
                "WHERE e.closed_day IS NULL"
            ).fetchall()

            weekday = day % 7
            candidates = []
            for ex in ex_rows:
                dep = deps.get(ex["deployment_id"])
                if dep is None or weekday not in dep["windows"]:
                    continue
                current_ver = dep["packages"].get(ex["package"])
                if current_ver is None:
                    continue
                cur_t = version_tuple_cached(current_ver)
                adv_ranges = json.loads(ex["ranges"])
                closing = self._closing_version(conn, ex["package"], cur_t, adv_ranges)
                if closing is None:
                    continue
                weight = dep["criticality"] * ex["severity"]
                if ex["exploited_day"] is not None and ex["exploited_day"] <= day:
                    weight *= 10
                if day > ex["fix_by"]:
                    weight *= 5
                candidates.append((
                    -weight,
                    ex["deployment_id"],
                    ex["advisory_id"],
                    ex["package"],
                    current_ver,
                    closing,
                ))
            candidates.sort(key=lambda item: (item[0], item[1], item[2]))

            upgrades = []
            used = set()
            for _negw, did, _aid, pkg, _cur, closing in candidates:
                if len(upgrades) >= slots:
                    break
                if (did, pkg) in used:
                    continue
                used.add((did, pkg))
                upgrades.append({
                    "deployment_id": did,
                    "package": pkg,
                    "version": closing,
                })

            conn.execute(
                "INSERT INTO plans(day, slots, upgrades) VALUES(?, ?, ?)",
                (day, slots, json.dumps(upgrades)),
            )
            self.store.raise_highest(day)
            return 201, {"plan": {"day": day, "slots": slots, "upgrades": upgrades}}

        return self.run_idempotent(caller, "/plans", headers, body, action)

    def _closing_version(self, conn, package: str, current: tuple[int, int, int],
                         adv_ranges: list[dict]):
        """Oldest released version newer than current outside every advisory range."""
        rows = conn.execute(
            "SELECT version, major, minor, patch FROM releases WHERE package=? "
            "AND (major>? OR (major=? AND (minor>? OR (minor=? AND patch>?)))) "
            "ORDER BY major, minor, patch",
            (package, current[0], current[0], current[1], current[1], current[2]),
        ).fetchall()
        for r in rows:
            vt = (r["major"], r["minor"], r["patch"])
            if not in_ranges(adv_ranges, vt):
                return r["version"]
        return None


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

SERVICE: Service | None = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ExposureStage1/1.0"

    def log_message(self, fmt, *args):  # keep stdout quiet under load
        return

    # -- response helpers --

    def _send_json(self, status: int, payload) -> None:
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_body(self) -> bytes:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            return b""
        try:
            length = int(length_header)
        except ValueError:
            fail("validation_failed", "invalid Content-Length")
        if length < 0 or length > 64 * 1024 * 1024:
            fail("validation_failed", "request body too large")
        return self.rfile.read(length)

    # -- entry points --

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def _dispatch(self, method: str):
        assert SERVICE is not None
        try:
            with SERVICE.lock:
                self._handle(method)
        except ApiError as exc:
            try:
                self._send_json(exc.status, exc.envelope())
            except Exception:
                pass
        except Exception:
            # Never leak internals; still answer with a JSON error envelope.
            try:
                self._send_json(
                    500, {"error": {"code": "internal_error", "message": "internal error"}}
                )
            except Exception:
                pass

    def _handle(self, method: str):
        svc = SERVICE
        assert svc is not None
        split = urlsplit(self.path)
        path = unquote(split.path)
        query = parse_qs(split.query, keep_blank_values=True)
        raw_body = self._read_body()

        # Public endpoints.
        if path == "/health" and method == "GET":
            self._send_json(200, {"status": "ok"})
            return
        if path == "/_test/reset" and method == "POST":
            body = parse_json_bytes(raw_body)
            svc.handle_reset(body)
            self._send_empty(204)
            return
        if path == "/_test/export" and method == "GET":
            self._send_json(200, svc.handle_export())
            return
        if path == "/_test/import" and method == "POST":
            body = parse_json_bytes(raw_body)
            svc.handle_import(body)
            self._send_empty(204)
            return

        # Authentication.
        auth = self.headers.get("Authorization")
        if auth is None or not auth.startswith("Bearer ") or len(auth) <= 7:
            fail("unauthenticated", "missing or invalid Authorization header", 401)
        token = auth[7:]
        identity = svc.resolve_token(token)
        if identity is None:
            fail("unauthenticated", "unknown token", 401)
        role, team_id = identity
        if role == "team":
            caller = f"team:{team_id}"
        else:
            caller = role

        # Route and permission.
        if method == "POST" and path == "/tokens":
            self._require(role, {"ops"})
            body = parse_json_bytes(raw_body)
            status, resp = svc.post_tokens(caller, self.headers, body, None)
            self._send_json(status, resp)
            return

        if method == "POST" and path == "/releases":
            self._require(role, {"feed"})
            body = parse_json_bytes(raw_body)
            status, resp = svc.post_releases(caller, self.headers, body)
            self._send_json(status, resp)
            return

        if method == "POST" and path == "/advisories":
            self._require(role, {"feed"})
            body = parse_json_bytes(raw_body)
            status, resp = svc.post_advisories(caller, self.headers, body)
            self._send_json(status, resp)
            return

        m = re.fullmatch(r"/advisories/([^/]+)/exploited", path)
        if m is not None and method == "POST":
            self._require(role, {"feed"})
            aid = m.group(1)
            check_id(aid, "advisory_id")
            if svc.store.get_advisory(aid) is None:
                fail("not_found", "unknown advisory", 404)
            body = parse_json_bytes(raw_body)
            status, resp = svc.post_exploited(caller, aid, self.headers, body)
            self._send_json(status, resp)
            return

        m = re.fullmatch(r"/advisories/([^/]+)", path)
        if m is not None and method == "GET":
            self._require(role, {"ops"})
            aid = m.group(1)
            check_id(aid, "advisory_id")
            resp = svc.get_advisory(aid)
            self._send_json(200, resp)
            return

        m = re.fullmatch(r"/deployments/([^/]+)/scans", path)
        if m is not None and method == "POST":
            self._require(role, {"scanner"})
            did = m.group(1)
            check_id(did, "deployment_id")
            if svc.store.get_deployment(did) is None:
                fail("not_found", "unknown deployment", 404)
            body = parse_json_bytes(raw_body)
            status, resp = svc.post_scan(caller, did, self.headers, body)
            self._send_json(status, resp)
            return

        m = re.fullmatch(r"/deployments/([^/]+)/changes", path)
        if m is not None and method == "POST":
            self._require(role, {"ops"})
            did = m.group(1)
            check_id(did, "deployment_id")
            if svc.store.get_deployment(did) is None:
                fail("not_found", "unknown deployment", 404)
            body = parse_json_bytes(raw_body)
            status, resp = svc.post_changes(caller, did, self.headers, body)
            self._send_json(status, resp)
            return

        m = re.fullmatch(r"/deployments/([^/]+)", path)
        if m is not None and method == "GET":
            self._require(role, {"ops", "team"})
            did = m.group(1)
            check_id(did, "deployment_id")
            dep = svc.store.get_deployment(did)
            if dep is None:
                fail("not_found", "unknown deployment", 404)
            if role == "team" and dep["team_id"] != team_id:
                fail("not_found", "unknown deployment", 404)
            self._send_json(200, {"deployment": deployment_json(dep)})
            return

        if method == "GET" and path == "/exposures":
            self._require(role, {"ops", "team"})
            resp = svc.get_exposures(role, team_id, query)
            self._send_json(200, resp)
            return

        if method == "POST" and path == "/plans":
            self._require(role, {"ops"})
            body = parse_json_bytes(raw_body)
            status, resp = svc.post_plans(caller, self.headers, body)
            self._send_json(status, resp)
            return

        if method == "GET" and path == "/summary":
            self._require(role, {"ops"})
            self._send_json(200, svc.get_summary())
            return

        fail("not_found", "no such endpoint", 404)

    @staticmethod
    def _require(role: str, allowed: set) -> None:
        if role not in allowed:
            fail("forbidden", "this caller may not make this request", 403)


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


def main() -> None:
    global SERVICE
    port = int(os.environ.get("PORT", "8080"))
    data_dir = os.environ.get("DATA_DIR", "/data")
    db_path = os.path.join(data_dir, "exposure.sqlite3")
    store = Store(db_path)
    SERVICE = Service(store)
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    server.request_queue_size = 256
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            store.conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
