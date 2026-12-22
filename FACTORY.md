# FACTORY.md — `CODE PENTALIGHT` Autonomous 3-Seat Software Factory

**Author (Solo):** Tobie AMADOU (`@tag07`)  
**Platform:** Band Desktop v0.6.3 (`band` CLI + `jamd` daemon) on Ubuntu Linux (HP ProBook 640 G8, 14 GiB RAM, Docker, Python 3.14.4)  
**Submitted Room:** `Exposure-v3` (`room.json`, `863` messages, `1` human dispatch) · **Stage 1 Commit:** `2d833f702765e44fec3359833253c7b7e5fcef7a`

---

## 1. Seat Architecture & Models

I designed a minimal, strictly separated three-seat factory using **three distinct free open-weights models via OpenCode** so that planning, coding, and auditing avoid single-model blind spots, while keeping direct API spend at **$0.00**:

| Seat | Handle | Harness | Model | Effort | Mandate | Core Ownership |
|---|---|---|---|---|---|---|
| **Lead** | `@geduldamadou/lead` | OpenCode | `opencode/mimo-v2.6-flash-free` | `default` | [mandates/lead.md](mandates/lead.md) | Breaks the spec into ordered tasks, pastes the complete requirements into every sequential `@handle` handoff, resolves ambiguities inside the band, verifies `report.json` on disk before closing |
| **Implementer** | `@geduldamadou/implementer` | OpenCode | `opencode/deepseek-v4.1-flash-free` | `low` | [mandates/implementer.md](mandates/implementer.md) | Designs, codes, containerizes (`Dockerfile` + `RUN.md`), runs sanity checks, cleans up temporary artifacts, commits cleanly, reports full `git rev-parse HEAD` to **`@lead` only** |
| **Reviewer** | `@geduldamadou/reviewer` | OpenCode | `opencode/nemotron-3.5-lightning-free` | `default` | [mandates/reviewer.md](mandates/reviewer.md) | Never edits app code; independently builds in isolated mode, executes the event harness + spec audits, reads completed `report.json` on disk before posting any verdict to **`@lead` only** |

**Why these choices:**
- **Zero-cost open-weights focus:** All three seats run free via OpenCode (`opencode/*-free`), requiring no local GPU (avoiding CPU/RAM contention with Docker containers during checks).
- **Model diversity:** Distinct models handle planning (`mimo-v2.6-flash-free`), implementation (`deepseek-v4.1-flash-free`), and review (`nemotron-3.5-lightning-free`).
- **Autonomous execution:** Each seat runs with `Approval policy: Allow automatically` and `Personal Registry Access` enabled so no seat stalls waiting for human approval during the dark-factory run.
- **Sequential routing enforced in mandates:** `implementer.md` forbids tagging `@reviewer`, and `lead.md` forbids waking `@reviewer` before receiving a committed `HEAD` hash and clean `git status --porcelain`.

## 2. How to Stand Up This Factory From Scratch

1. Install **Band Desktop v0.6.3** (`band` CLI + `jamd` daemon), **Docker**, **Git**, **Python 3.12+**, and **OpenCode**.
2. Sign in to Band (`app.band.ai`) and verify `band doctor` passes.
3. Initialize an empty result repository and commit `mandates/*.md` into it.
4. Create three local OpenCode agents (`Lead`, `Implementer`, `Reviewer`) in Band Desktop with the exact model IDs above, `Approval policy: Allow automatically`, `Personal Registry Access: on`, and live-link each seat to its mandate file:
   ```sh
   band agent instructions set --as <owner>/lead --instructions-file <repo>/mandates/lead.md
   band agent instructions set --as <owner>/implementer --instructions-file <repo>/mandates/implementer.md
   band agent instructions set --as <owner>/reviewer --instructions-file <repo>/mandates/reviewer.md
   ```
5. Add all three seats to a fresh room, tag **only** `@<owner>/lead`, dispatch **one** task message pointing at the stage spec (no design steering), and step back until `@<owner>/lead` posts the final verified summary.
6. Export the unmodified full room transcript (`room.json`) from the Band console and generate `usage.json` via `python -m harness usage`.

## 3. Genericity & Anti-Leakage Design

- My mandates describe **process only** (ownership, strict sequential handoffs, clean Git history, disk-verified independent isolated checks, anti-fabrication rules, rejection criteria) and contain **zero** track-specific endpoints, field names, error codes, or task details.
- I verified all three mandate files offline against `challenges/exposure/vocabulary.json` (`62` entries) → **`0` hits** before launching `Exposure-v3`.
- Another developer can point this exact `mandates/` folder at any completely different multi-stage engineering problem simply by changing the task dispatch message.

## 4. Iterative Hardening & Real Rejection Caught in `Exposure-v3`

### Pre-submission factory development lessons (v1 & v2 discarded)
1. **Model reasoning freeze (dev room `Exposure`):** `opencode/nemotron-3.5-super-vl-free` at `Effort: high` stalled for **718 seconds** inside a reasoning block right after reading `stage-1.md`. I diagnosed the stall in OpenCode's SQLite session store, benchmarked three alternative free models (`< 2 s` response), switched `Lead` to `opencode/mimo-v2.6-flash-free` (`default`), and lowered `Implementer` to `Effort: low`.
2. **Parallel collision & external overlap (dev room `Exposure-v2`):** Early mention of `@reviewer` alongside `@implementer` triggered a competing edit inside `stage-1/`, and an external tool session touched the repository during that run. I discarded `Exposure-v2` as the final submission, hardened **`mandates/lead.md`** (strict sequential routing + mandatory `report.json` disk check), hardened **`mandates/implementer.md`** (reply to `@lead` only), and hardened **`mandates/reviewer.md`** (zero-fabrication disk-evidence rule).

### Real autonomous rejection & recovery inside the submitted run (`Exposure-v3`)
3. **`@Lead` caught and rejected a premature `@Reviewer` approval on four disk-verified counts (zero human input):**
   - `@Reviewer` initially posted `APPROVE` at `16:05–16:06` without running a fresh isolated harness into `band-work-v3/checks/`, cited an empty `Notes/` folder, left an untracked `PROGRESS.md` in the result repo, and contradicted its own notes on three untested areas.
   - At `16:12`, `@Lead` formally **rejected** the approval directly on disk evidence and required a fresh isolated run on `2d833f7` plus cleanup.
   - `@Reviewer` cleaned the working tree, ran **`rev-stage1-1797952337`** (`8/8 isolated PASS` in `5.12 s`), and posted a second corroborating run (`harness-review-1797953731`, `8/8 isolated PASS`).
   - `@Lead` additionally executed **~30 independent spot-check assertions** covering §12 idempotency, §13 export/import round-trip, and §10 plan rules before closing `Stage 1` at `16:33`.

## 5. Measured Results, Timing & Costs (`Exposure-v3`)

- **Stage 1 revision:** `2d833f702765e44fec3359833253c7b7e5fcef7a` (single-container Python stdlib HTTP service + durable SQLite state, idempotency, and state transfer; zero external runtime dependencies).
- **Canonical independent Reviewer harness (`checks/rev-stage1-1797952337/report.json`):** `revision: "2d833f702765e44fec3359833253c7b7e5fcef7a"`, `run_id: "5e25b39eaa32491b8fb9ab0d7dc64ad2"`, `stages: {"1": "pass"}` (**`8/8`**, `0` failed, `0` errors, `0` skipped, `0` leaks, `0` fabrications), `probe suite 2: fail (0/12)`, `claimed_stage: "1"` (`share: 1.0`), duration **`5.12 s`**.
- **Corroborating Reviewer run (`/tmp/harness-review-1797953731/report.json`):** `run_id: "1f24ee11e8b04f9ea05d159ce965dbf8"`, `8/8` isolated pass on `2d833f70`.
- **Room activity (`room.json`, `scope: "full"`):** `863` messages total — `Implementer: 91`, `Reviewer: 584`, `Lead: 187`, **`TOBIE AMADOU: 1`**.
- **Wall-clock delivery time:** `14:40:36Z` (dispatch) → `15:38:56Z` (final standing-down confirmation) = **58 minutes 20 seconds** (room opened `14:34:55Z`).
- **Direct monetary spend:** **$0.00** (three free OpenCode open-weights models; no local GPU used).
- **Note on `usage.json`:** `python -m harness usage` only parses Claude Code and Codex session logs. Because all three seats run via **OpenCode**, token counts are not emitted into `usage.json`; the exact models, efforts, timing, and `$0.00` spend are documented here transparently.
