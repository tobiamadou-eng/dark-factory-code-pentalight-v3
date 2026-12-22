# Exposure — Stage 1

Single-container Python service implementing the Stage 1 Exposure HTTP API.
It uses only the Python standard library, binds to the port in `PORT`, and
keeps durable state in SQLite (WAL, `synchronous=FULL`) under `DATA_DIR`
(default `/data`), so every response already sent survives a restart,
including SIGKILL.

## Build

```sh
docker build -t exposure-stage1 .
```

## Run

```sh
docker run --rm -p 8080:8080 -e PORT=8080 exposure-stage1
```

Then check:

```sh
curl -s http://127.0.0.1:8080/health
```

No manual setup, migrations, or runtime network access are required.
