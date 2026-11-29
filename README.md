<div align="center">

# greenhouse

**Smart plant irrigation system with Tuya IoT sensors, evidence-based plant care, and self-learning efficiency analysis.**

[![Release](https://img.shields.io/github/v/release/giocaizzi/greenhouse)](https://github.com/giocaizzi/greenhouse/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org)
[![CI](https://github.com/giocaizzi/greenhouse/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/giocaizzi/greenhouse/actions/workflows/ci.yml)
[![Coverage](https://codecov.io/gh/giocaizzi/greenhouse/graph/badge.svg)](https://codecov.io/gh/giocaizzi/greenhouse)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

</div>

---

## Overview

**greenhouse** monitors soil moisture, temperature, humidity, and light from Tuya-compatible sensors and makes smart irrigation decisions based on evidence-based plant care data. It learns from past irrigation cycles to detect efficiency issues, blocked drips, and unresolvable plant conflicts.

```bash
uv sync
uv run greenhouse-server        # start REST API + web UI
uv run greenhouse check --all   # check all clusters
```

## How it decides

1. **Reads** sensor data from Tuya Cloud, synced to a local SQLite archive.
2. **Decides** using a typed `IrrigationDecision` pipeline: leak hold, cooldown, quiet hours, weather skip, stress detection, per-cluster irrigation windows, multi-sensor conflict resolution (the driest plant drives the call), trend and seasonal adjustments, vacation rationing, evidence-based moisture targets. Every evaluation produces a structured `Reason` trail and is persisted whether or not it was acted on.
3. **Acts** on Tuya irrigators local-first over protocol v3.5 (run length and the dry-run safety read are local; the on/off switch pulse goes through the Tuya Cloud API). A timed start whose local run length cannot be set is refused before the pump switches on. Before any start the server checks device health, the per-day caps and the global dry-run switch. A pump watcher stops a run that goes dry, and a leak check after every real start holds the cluster on a suspected stuck valve.
4. **Learns** — builds per-plant absorption/drainage profiles; raises advisory alerts (blocked drip, rapid drainage, chronic underwatering, unresolvable conflict). Learning never blocks decisions.
5. **Persists** sensor readings, irrigation events, decision logs, alerts, activity events, and sensor-to-plant assignment history in a local SQLite archive. Tuya Cloud is the live source; SQLite is the permanent record.

The `irrigation_windows` table holds optional per-cluster allowed watering hours (with a weekday bitmask): with windows configured the engine skips outside them (emergency runs included); with none, every hour is allowed. Night protection comes from quiet hours, which a fresh install seeds at 00:00–05:00 local. The `sensor_assignments` table records every time a probe is moved between plants, so historical readings remain attributed to the plant they were actually measuring — not whichever plant the sensor currently points at.

## Interfaces — four ways in, one source of truth

| Interface | URL | Notes |
|-----------|-----|-------|
| **JSON REST API** | `/api/v1` | Authoritative entry point. JWT-bearer auth (`POST /api/v1/auth/login`). OpenAPI docs at `/docs`. |
| **Web UI** | `/` | HTMX + Jinja2 server-rendered. Session cookie auth via `/login`. Pages cover dashboard, per-plant charts, irrigators, history, decisions, scheduler, alerts, **vacation**, **irrigation windows**, and health. |
| **CLI** | `greenhouse` | Thin `httpx` client against `/api/v1`. No DB access. `greenhouse tui` opens an interactive terminal dashboard. |
| **MCP server** | `/mcp` | Every `/api/v1` endpoint as an MCP tool via FastMCP (stateless Streamable HTTP). Bearer-token auth (`GREENHOUSE_MCP_TOKEN`). Fails closed: unset or empty token → 503. |

Stop the server and all four go dark. Anything new the CLI or an MCP tool should be able to do must first exist as an API endpoint.

### Authentication

- **API and Web UI**: a single admin user is bootstrapped from `GREENHOUSE_AUTH_ADMIN_USERNAME` / `GREENHOUSE_AUTH_ADMIN_PASSWORD` on first boot. `POST /api/v1/auth/login` returns a JWT signed with `GREENHOUSE_AUTH_SECRET_KEY`; pass it as `Authorization: Bearer …`. The web UI sets a cookie. For local development, set `GREENHOUSE_AUTH_ENABLED=false` to disable auth entirely (never do this in production).
- **MCP**: gated by a separate static bearer token (`GREENHOUSE_MCP_TOKEN`). Generate with `openssl rand -hex 32`. The MCP layer can actuate physical hardware (`/clusters/{id}/irrigate`, `/irrigators/{id}/start`, bulk emergency stop), so treat the token like a root credential, never commit it, and rotate on suspected compromise.

> **Warning:** Both auth boundaries are mandatory in production. The MCP token is not the API token — they protect different surfaces and must be set independently.

## Getting Started

### Prerequisites

- Python 3.11+
- [uv](https://github.com/astral-sh/uv) package manager
- Tuya Cloud credentials ([Tuya IoT Platform](https://iot.tuya.com/))

### Installation

```bash
git clone https://github.com/giocaizzi/greenhouse.git
cd greenhouse
uv sync
```

### Configuration

Copy `.env.example` and fill in your Tuya credentials:

```bash
cp .env.example .env
```

| Variable | Required | Description |
|----------|----------|-------------|
| `TUYA_CLIENT_ID` | Yes | Tuya IoT Platform client ID |
| `TUYA_CLIENT_SECRET` | Yes | Tuya IoT Platform client secret |
| `TUYA_REGION` | Yes | `eu`, `us`, `cn`, or `in` |
| `GREENHOUSE_AUTH_SECRET_KEY` | Yes (prod) | JWT signing key for API/Web auth. Generate with `openssl rand -hex 32`. |
| `GREENHOUSE_AUTH_ADMIN_USERNAME` | Yes (prod) | Admin username bootstrapped on first boot. |
| `GREENHOUSE_AUTH_ADMIN_PASSWORD` | Yes (prod) | Admin password (hashed at rest). |
| `GREENHOUSE_MCP_TOKEN` | Yes (for MCP) | Static bearer token for `/mcp` (`Authorization: Bearer …` only). Unset, empty or whitespace-only → MCP fails closed with 503. |
| `GREENHOUSE_AUTH_ENABLED` | No | Set to `false` to disable API/Web auth in local dev. Default: `true`. |
| `GREENHOUSE_HOST` / `GREENHOUSE_PORT` | No | Bind address and port (default `127.0.0.1:8000`, loopback only — the API and `/mcp` can switch pumps on). Set `GREENHOUSE_HOST=0.0.0.0` to listen on every interface; the Docker image and `docker-compose.yml` already do. |
| `GREENHOUSE_DB_URL` | No | SQLite URL (default: `sqlite:///data/irrigation.db`) |
| `GREENHOUSE_SERVER_URL` | No | CLI/TUI/MCP client server URL (default for CLI/TUI: `http://localhost:8000`) |
| `GREENHOUSE_CHECK_CRON_HOURS` | No | Cron `hour` field for the `check_all` job, e.g. `*`, `0,6,12,18`, `*/3`, `6-20/2` (default: `*` = hourly at :00). Validated at startup; an invalid expression stops the server with an error naming the variable. (The old `IRRIGATION_CHECK_INTERVAL_HOURS` is no longer read — an `.env` that still sets it silently gets hourly checks; write `*/N` here instead.) |
| `GREENHOUSE_SYNC_INTERVAL_MINUTES` | No | Minutes between Tuya Cloud sensor syncs (default: `180`). Must be > 0. |
| `GREENHOUSE_ENABLE_SCHEDULER` | No | Set to `false` to run without background jobs (no automatic checks, syncs or health polls). Default: `true`. |
| `GREENHOUSE_PLANT_DB_PATH` | No | Alternative `plant_database.json` (default: the copy shipped in `greenhouse-core`). |
| `GREENHOUSE_WEATHER_LAT` / `GREENHOUSE_WEATHER_LON` | No | Location for Open-Meteo forecasts (default: Milan). |
| `GREENHOUSE_NTFY_SERVER_URL` / `GREENHOUSE_NTFY_TOPIC` / `GREENHOUSE_NTFY_TOKEN` | No | Push notifications via [ntfy](https://ntfy.sh); unset → no pushes. The server URL must be `http://` or `https://` with a host (otherwise the server refuses to start). Which categories fire is a per-user preference. |

All settings and secrets are read **only** under their `GREENHOUSE_` names (never bare `MCP_TOKEN` or legacy `IRRIGATION_*` names); the server logs a startup warning naming each ignored legacy variable it finds.

### Usage

```bash
# Start the server (API at /api/v1, web UI at /)
uv run greenhouse-server

# Set up a cluster
uv run greenhouse cluster add "Living Room" --environment indoor
uv run greenhouse plant add "Monstera deliciosa" --cluster 1
uv run greenhouse sensor add --cluster 1 --device-id YOUR_DEVICE_ID --name "Monstera Sensor" --type tuya.tr301z

# Operations
uv run greenhouse status 1          # full cluster overview
uv run greenhouse irrigate 1        # smart irrigation pipeline
uv run greenhouse check --all       # check all clusters + alerts
uv run greenhouse learn 1           # learning report
uv run greenhouse stats 1 --days 7  # irrigation statistics
```

### Terminal UI

```bash
uv run greenhouse tui                                   # local server
greenhouse --server http://greenhouse.lan:8000 tui      # any reachable server
```

A full-screen dashboard in the terminal that covers the whole system: animated pixel-art plants that wilt, sparkle and get rained on as moisture changes; live charts, overlay and heatmap; decision trails, forecast, insights, learning report and efficacy; alerts, activity, data quality and system health; and every action and edit — irrigate / water-now / stop / check / sync, clusters, plants, sensors, irrigators, windows, config, vacation and preferences — mostly behind forms and confirmation dialogs (sensor sync, health snapshot and alert acknowledge / resolve run on the key press). Press `d` `a` `l` `s` `o` to switch screens, `/` to search, `enter` to open a cluster, `?` for keys, `q` to quit.

To use it from another machine, install just the client (it has no server dependencies and talks HTTP only):

```bash
uv tool install "greenhouse-cli @ git+https://github.com/giocaizzi/greenhouse#subdirectory=libs/greenhouse-cli"
export GREENHOUSE_SERVER_URL=http://greenhouse.lan:8000
greenhouse login && greenhouse tui
```

Same data is also available via:

- **Web UI** — open `http://localhost:8000/` for the HTMX dashboard: clusters, per-plant charts, irrigators, history, decisions, scheduler, alerts, vacation windows, irrigation windows, system health.
- **REST API** — `http://localhost:8000/api/v1/...`; OpenAPI docs at `http://localhost:8000/docs`. Authenticate via `POST /api/v1/auth/login` to obtain a JWT.
- **MCP server** — `http://localhost:8000/mcp` (stateless streamable HTTP). Set `GREENHOUSE_MCP_TOKEN` and pass it as a bearer token; point an MCP client (e.g. Claude Desktop) at it and every API endpoint shows up as a tool.

## Development

```bash
make check         # full local gate: pre-commit + import contracts + strict types + size limits + coverage
make test          # uv run pytest  (add -n auto for parallel runs via pytest-xdist)
make lint          # uv run ruff check libs/ tests/
make format        # uv run ruff format libs/ tests/
make lint-imports  # import-linter layering contracts
make typecheck     # mypy --strict over the strict module list
make sizecheck     # function / file size limits
make coverage      # pytest with coverage (60% threshold)
make help          # every target
```

CI runs ruff, the import-linter / mypy / size gates (`static` job), pre-commit hygiene, hadolint, gitleaks and the test suite with coverage. The suite includes golden (characterization) tests under `tests/golden/`; regenerating them (`GOLDEN_UPDATE=1`) is reserved for commits that intentionally change the pinned behavior — see AGENTS.md.

See [AGENTS.md](AGENTS.md) for full developer guide, package structure, and testing conventions.

## Upgrading an existing deployment

- **Rename all `IRRIGATION_*` environment variables to `GREENHOUSE_*`.** Every server, core, Docker, and CLI/TUI variable now uses the `GREENHOUSE_` prefix (`GREENHOUSE_DB_URL`, `GREENHOUSE_HOST`, `GREENHOUSE_PORT`, `GREENHOUSE_DEBUG`, `GREENHOUSE_PLANT_DB_PATH`, `GREENHOUSE_WEATHER_LAT`/`_LON`, `GREENHOUSE_SYNC_INTERVAL_MINUTES`, `GREENHOUSE_CHECK_CRON_HOURS`, `GREENHOUSE_ENABLE_SCHEDULER`, `GREENHOUSE_AUTH_ENABLED`, `GREENHOUSE_AUTH_TOKEN_TTL_MINUTES`, `GREENHOUSE_AUTH_COOKIE_NAME`, `GREENHOUSE_AUTH_COOKIE_SECURE`, `GREENHOUSE_PUMP_WATCHER_*`, `GREENHOUSE_TZ`, and `GREENHOUSE_SERVER_URL`). Legacy `IRRIGATION_*` and bare secret spellings (`MCP_TOKEN`, …) are ignored with a startup warning naming each ignored variable found in the environment.
- **Bind address.** A host install now listens on `127.0.0.1` only; set `GREENHOUSE_HOST=0.0.0.0` to keep LAN access. Docker deployments are unaffected (the image and `docker-compose.yml` set it).
- **Database upgrade.** `alembic upgrade head` runs at startup. The data-only revision `a1d3f5b7c902` rewrites leftover legacy device types (`tuya_cloud`, `tuya_local`, `soil_moisture`, `temp_humidity`, `light`, empty) to the model keys `rainpoint.ik10pw` / `tuya.tr301z`. A database created before Alembic (tables but no `alembic_version`) no longer starts: compare it with head and run `alembic stamp head` by hand.
- **Behavior changes to expect:**
  - `dry_run_global` is now enforced: if it is on, no pump starts (automatic runs log a `dry_run_global` skip, manual starts answer 409).
  - Per-day caps set only in the global config now bind every cluster, and automatic runs as well (`daily_cap_hit`).
  - A forced irrigate is recorded as manual, and every real start gets a post-watering leak check.
  - API and MCP responses mask `local_key` as `••••••••` (sending the mask back keeps the stored key).
  - Open `sensor_fault` alerts left by the old water-warning mapping are resolved at startup. Old open `pump_dry_run` alerts must be resolved by hand.
  - `IRRIGATION_CHECK_INTERVAL_HOURS` is no longer read: use `GREENHOUSE_CHECK_CRON_HOURS=*/N`.
  - The engine judges each sensor's newest reading against its own plant's moisture band, and ignores a sensor whose newest reading is more than 4 h old. Critical water stress follows the plants' targets (a cactus is no longer dosed as an emergency at 28 %), and emergency runs (device water warning, critical stress, the no-sensor fallback) now obey irrigation windows and vacation budgets.
  - Time edges are exclusive: a start exactly 6 h ago no longer blocks, a leak hold ends exactly 24 h after its alert was last seen, and a vacation is over at its end time.
  - The CLI prints a clean `Error:` line (exit 1) for timeouts and malformed responses, and a bare command group (`greenhouse cluster`) prints its help and exits 0.
  - A SQLite file database now runs in WAL mode, so the data directory also holds `irrigation.db-wal` and `irrigation.db-shm`. Back up with `sqlite3 .backup`, not a file copy: see [docs/runbook-database-backup.md](docs/runbook-database-backup.md).

## Releases

Versioning is automated by [release-please](https://github.com/googleapis/release-please).
Push [Conventional Commits](https://www.conventionalcommits.org/) to `main` and
the bot will keep a Release PR open; merging it bumps `pyproject.toml` (root +
all three workspace packages), regenerates `CHANGELOG.md`, tags `vX.Y.Z`, and
publishes the GitHub Release. The new tag then triggers
`.github/workflows/cd.yml` to build and push the signed Docker image to GHCR.

## License

[MIT](LICENSE)
