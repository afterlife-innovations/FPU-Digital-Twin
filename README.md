# FPU Digital Twin

[![Build status](https://img.shields.io/badge/build-not%20configured-lightgrey)](#development)
[![Backend API version](https://img.shields.io/badge/API-v4.0.0-blue)](#api-documentation)

The FPU Digital Twin is a web dashboard and API for monitoring and managing an
8S11P battery pack. It receives live BMS telemetry, displays pack and cell
health, tracks assembly and maintenance information, and can send WhatsApp
alerts for detected anomalies.

The project is intended for developers, battery-system operators, and
contributors working on battery telemetry and diagnostics. It is a monitoring
and data-management tool; it does not replace the pack's BMS, protective
circuitry, or safe charging procedures.

## Contents

- [Features](#features)
- [Architecture](#architecture)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Usage](#usage)
- [API documentation](#api-documentation)
- [Development](#development)
- [Contributing](#contributing)
- [License](#license)
- [Troubleshooting](#troubleshooting)

## Features

- Live telemetry visualization with Socket.IO updates and REST polling.
- Cell-level voltage, temperature, state-of-health, anomaly, and trend views.
- Raw telemetry ingestion for an ESP32/RS485 bridge, as well as a full
  telemetry-payload endpoint.
- Pack assembly map, cell assignment, replacement-candidate, and maintenance
  workflows.
- Proxy access to cell passport and pack-builder data from Afterlife
  Intelligence.
- BMS status and recent-frame inspection.
- CSV/JSON telemetry export.
- Local telemetry analytics using DuckDB, with date filtering, cell observer
  estimate trends, series-group balance, pack thermal analysis, and
  gap-aware charge/discharge efficiency estimates.
- CallMeBot/WhatsApp notifications for newly active anomalies. A pack-voltage
  alert instructs the operator to charge when voltage is **24.85 V or lower**.
  The alert is sent again only after voltage has recovered above the threshold
  and then drops to it again.

## Architecture

| Component | Technology | Location |
| --- | --- | --- |
| Web dashboard | React, Vite, Three.js, Zustand | `frontend/` |
| API and Socket.IO server | FastAPI, Python Socket.IO | `backend/app/` |
| Data storage | SQLite by default; PostgreSQL is supported | `backend/app/database.py` |
| Hardware bridge | ESP32 Arduino sketch for an RS485 BMS | `firmware/esp32_rs485_bridge/` |

The backend defaults to an 8-series, 11-parallel pack with ID
`PACK-8S11P-001`. Pack dimensions and the default ID can be changed through
environment configuration. The API metadata identifies the backend as version
`4.0.0`.

## Requirements

- Python 3.10 or later.
- Node.js 20.19+ or 22.12+ and npm (required by the Vite 8 frontend).
- Git.
- Optional: a PostgreSQL database for PostgreSQL-backed deployments.
- Optional hardware: an ESP32 Dev Module running Arduino-ESP32 core 3.x, an
  RS485 transceiver, and the WiFiManager Arduino library.

## Installation

### 1. Get the source

```bash
git clone https://github.com/afterlife-innovations/FPU-Digital-Twin.git
cd FPU-Digital-Twin
```

### 2. Install backend dependencies

Create and activate a virtual environment from the repository root.

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r backend\requirements.txt
```

If PowerShell blocks virtual-environment activation, use the Python executable
directly at `.venv\Scripts\python.exe`.

**macOS/Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r backend/requirements.txt
```

### 3. Install frontend dependencies

```bash
cd frontend
npm ci
cd ..
```

### 4. Configure and initialize the backend

Create `backend/.env` for local settings. The backend reads this file when
started with `backend/` as its working directory. For the default local setup:

```dotenv
PACK_ID=PACK-8S11P-001
SERIES_COUNT=8
PARALLEL_COUNT=11
TOTAL_CELLS=88
DATABASE_BACKEND=sqlite
```

Initialize the database tables once. Run the command from the `backend/`
directory:

```bash
cd backend
python -c "import asyncio; from app.database import init_db; asyncio.run(init_db())"
cd ..
```

`init_db()` creates missing tables; it is not a database-migration system.
Back up production data and use a deliberate migration process when changing
existing schemas.

### 5. Start the services

Start the backend in one terminal:

```bash
cd backend
python run.py
```

It serves port `8000` and is reachable locally at `http://127.0.0.1:8000`.
The development server binds to all network interfaces; do not expose it to
untrusted networks. Start the frontend in a second terminal:

```bash
cd frontend
npm run dev
```

Open the Vite URL printed in the terminal (normally
`http://localhost:5173`). In development, the frontend uses port `8000` on the
same host by default. To point it elsewhere, create `frontend/.env` containing:

```dotenv
VITE_API_URL=http://127.0.0.1:8000
```

Restart Vite after changing frontend environment variables.

The repository also includes `start_system.bat` and `start_system.ps1` for
Windows. These scripts set `DATABASE_BACKEND=postgresql`; configure a valid
PostgreSQL `DATABASE_URL` in `backend/.env` before using them. For the default
SQLite development setup, use the two-terminal commands above.

## Configuration

Backend settings are read from environment variables or `backend/.env`.
Environment variable names are the uppercase form of the setting names.

| Variable | Default | Description |
| --- | --- | --- |
| `PACK_ID` | `PACK-8S11P-001` | Default pack identifier. |
| `SERIES_COUNT` | `8` | Number of series groups in the pack. |
| `PARALLEL_COUNT` | `11` | Number of parallel positions per series group. |
| `TOTAL_CELLS` | `88` | Pack cell count. Keep consistent with pack dimensions. |
| `CHARGING_CURRENT_LIMIT_A` | Unset | Optional configured charging-current limit. |
| `DATABASE_BACKEND` | `sqlite` | Select `sqlite` or `postgresql`. |
| `DATABASE_URL` | `sqlite+aiosqlite:///./digital_twin.db` | SQLAlchemy URL; used for PostgreSQL when `DATABASE_BACKEND=postgresql`. |
| `TWIN_API_KEY` | Unset | Required to authenticate `POST /telemetry/ingest/raw`. |
| `AFTERLIFE_API_BASE_URL` | `https://afterlife-int-production.up.railway.app` | Base URL for the Afterlife Intelligence API proxy. |
| `CALLMEBOT_API_KEY` | Unset | CallMeBot API key for WhatsApp notifications. |
| `CALLMEBOT_PHONE` | Unset | WhatsApp recipient configured with CallMeBot. |
| `VITE_API_URL` | Local host on port `8000` in development | Optional frontend API and Socket.IO base URL. |

For PostgreSQL, set a connection URL, for example:

```dotenv
DATABASE_BACKEND=postgresql
DATABASE_URL=postgresql+asyncpg://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require
```

Replace the placeholders with your database's connection details. URL-encode
reserved characters in usernames and passwords. Never commit real credentials,
API keys, or device Wi-Fi credentials. Provision a distinct, restricted API key
for each deployment.

The pack-charge notification threshold is currently a code constant, not an
environment setting: the bot sends a notification at or below **24.85 V** when
CallMeBot is configured. Notifications are edge-triggered: voltage must rise
above the threshold before another alert can be sent.

## Usage

### Open the dashboard and API docs

With both services running:

- Dashboard: `http://localhost:5173`
- Interactive API documentation: `http://127.0.0.1:8000/docs`
- OpenAPI schema: `http://127.0.0.1:8000/openapi.json`
- Backend health response: `http://127.0.0.1:8000/`

### Read the latest telemetry

```bash
curl http://127.0.0.1:8000/telemetry/latest
```

This endpoint returns HTTP `503` until telemetry is available (and, with the
PostgreSQL backend selected, until a persisted snapshot is available).

### Analyze logged telemetry

The dashboard's **Analytics** view runs a local DuckDB ELT against
`backend/telemetry_export.csv`. The first run loads the source into an ignored
local DuckDB file at `backend/analytics/telemetry_analytics.duckdb`; later runs
reuse that load while the CSV's size and modification time are unchanged. The
source CSV is never rewritten.

Choose optional **From** and **Through** dates (UTC; Through is inclusive), then
select **Run ELT & Analyze**. Leaving both dates blank analyzes all available
snapshots. The view shows pack and series-group trends, median DOD, logged SOC/SOH
estimates by cell position, thermal and resistance summaries, plus data-quality
warnings and short interpretations. Efficiency is integrated from timestamped
current/power samples, excludes intervals longer than 60 seconds, and is
presented as a date-window estimate rather than a verified complete-cycle
result. Cell voltage and temperature remain group/pack measurements where
that is what the BMS export provides.

To analyze a fresh export instead of the backend's local CSV, choose **Upload
telemetry CSV** before running the analysis. Files are uploaded directly to a
private Vercel Blob store, then downloaded temporarily by the backend for
DuckDB ELT processing and deleted after analysis. CSV files, gzip files
(`.gz`), and ZIP archives (`.zip`) are supported; a ZIP must contain exactly
one CSV. Export all columns from
`telemetry_export`; partial-column queries won't contain enough data for the
analysis.

### Send raw telemetry from a bridge

Set `TWIN_API_KEY` in `backend/.env`, restart the backend, then send the key in
the `X-API-Key` header. The example uses eight series-group voltages in volts;
the submitted pack voltage is at the charge-alert threshold.

**macOS/Linux**

```bash
export TWIN_API_KEY="your-local-api-key"
curl --fail-with-body -X POST http://127.0.0.1:8000/telemetry/ingest/raw \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${TWIN_API_KEY}" \
  --data '{
    "pack_id": "PACK-8S11P-001",
    "pack_voltage_v": 24.85,
    "pack_current_a": 0.0,
    "cell_voltages_v": [3.10625, 3.10625, 3.10625, 3.10625, 3.10625, 3.10625, 3.10625, 3.10625],
    "temperatures_c": [25.0]
  }'
```

**Windows PowerShell**

```powershell
$env:TWIN_API_KEY = "your-local-api-key"
curl.exe --fail-with-body -X POST http://127.0.0.1:8000/telemetry/ingest/raw `
  -H "Content-Type: application/json" `
  -H "X-API-Key: $env:TWIN_API_KEY" `
  --data-raw '{"pack_id":"PACK-8S11P-001","pack_voltage_v":24.85,"pack_current_a":0.0,"cell_voltages_v":[3.10625,3.10625,3.10625,3.10625,3.10625,3.10625,3.10625,3.10625],"temperatures_c":[25.0]}'
```

The raw endpoint returns a JSON status response. A real device should send its
measured values rather than the example values. The firmware sketch is under
`firmware/esp32_rs485_bridge/`. It currently targets an ESP32 Dev Module and a
MAX485-style transceiver. Its documented connections are MAX485 RO to ESP32
GPIO16 (through the sketch's recommended voltage divider), DI to GPIO17, DE/RE
to GPIO4, plus shared power, ground, and RS485 A/B to the BMS. Install the
WiFiManager Arduino library and Arduino-ESP32 core 3.x. Review and replace the
sketch's local configuration before flashing; never publish real API keys,
Wi-Fi credentials, or portal credentials.

### Submit a complete telemetry payload

Trusted integrations can submit the full schema to `POST /telemetry/ingest`.
Unlike the raw endpoint, this route does not require `TWIN_API_KEY`; protect it
at the network or deployment layer before exposing it beyond a trusted network.
Use the interactive API docs for the full `TelemetryPayload` schema.

### Receive WhatsApp charge alerts

Set both `CALLMEBOT_API_KEY` and `CALLMEBOT_PHONE` in `backend/.env` and restart
the backend. On telemetry ingestion, the backend sends the pack-voltage alert
when voltage is at or below 24.85 V. A successful notification marks the alert
active; it can be sent again after a later reading above 24.85 V clears it.

## API documentation

All endpoints are served by the FastAPI backend. Interactive schemas and
request/response models are available at `/docs`.

### Telemetry — `/telemetry`

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/telemetry/latest` | Fetch the latest telemetry snapshot. |
| `POST` | `/telemetry/ingest` | Ingest a full `TelemetryPayload`. |
| `POST` | `/telemetry/ingest/raw` | Ingest raw BMS values; requires `X-API-Key`. |
| `POST` | `/telemetry/observer/cell-metrics` | Configure per-cell observer/passport metrics. |
| `GET` | `/telemetry/history/{position}` | Fetch history for a cell position such as `S1-P1`. |
| `GET` | `/telemetry/trends` | Read current aggregate pack trends. |
| `GET` | `/telemetry/config/thresholds` | Read anomaly thresholds and pack dimensions. |
| `GET` | `/telemetry/anomalies` | Read current in-memory cell anomaly flags. |
| `GET` | `/telemetry/export?format=csv` | Export telemetry as CSV; `format=json` returns the latest snapshot. |

### Pack assembly and service — `/pack`

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/pack/{pack_id}/map` | Read the assembly map. |
| `POST` | `/pack/{pack_id}/map` | Assign a cell to a series/parallel position. |
| `POST` | `/pack/{pack_id}/map/bulk` | Assign multiple cells. |
| `DELETE` | `/pack/{pack_id}/map/S{series}-P{parallel}` | Unassign a cell position. |
| `DELETE` | `/pack/{pack_id}/map` | Clear the pack's assignments. |
| `GET` | `/pack/{pack_id}/progress` | Read assembly completion. |
| `GET` | `/pack/{pack_id}/replacements/{position}` | Find replacement candidates. |
| `POST` | `/pack/{pack_id}/replace-cell` | Record and execute a cell swap. |
| `GET` | `/pack/{pack_id}/maintenance` | Read maintenance history. |
| `GET` | `/pack/{pack_id}/map/history` | Read assembly-map version history. |
| `GET` | `/pack/sessions` or `/pack/afterlife/sessions` | List Afterlife Pack Builder sessions. |
| `GET` | `/pack/sessions/{session_id}` or `/pack/afterlife/sessions/{session_id}` | Read a Pack Builder session. |
| `POST` | `/pack/match` | Proxy a pack-matching request to Afterlife. |

### Passports — `/passport`

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/passport/list` | List cell passports. |
| `GET` | `/passport/search?q={query}` | Search by passport fields. |
| `GET` | `/passport/inventory/grades` | Read grade inventory; `refresh=true` requests a fresh query. |
| `GET` | `/passport/{battery_code}` | Read one cell passport. |
| `GET` | `/passport/{battery_code}/tests` | Read a cell's test history. |

Passport endpoints proxy the configured Afterlife Intelligence service and
therefore require network access to that service.

### Alerts — `/alerts`

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/alerts/rules` | Read the built-in alert-rule list. |
| `POST` | `/alerts/rules` | Submit an alert-rule object. |
| `GET` | `/alerts/active` | Read alert records held by the running API process. |
| `POST` | `/alerts/{alert_id}/acknowledge` | Acknowledge an alert record. |
| `POST` | `/alerts/{alert_id}/snooze` | Snooze an alert for a duration in minutes. |
| `GET` | `/alerts/history` | Read the in-memory alert action history. |
| `GET` | `/alerts/channels` | Read notification-channel configuration status. |
| `POST` | `/alerts/channels` | Return the channel configuration status. |

Alert rules, acknowledgement records, and history are currently in-memory API
state. WhatsApp delivery is configured through backend environment settings,
not through the channel update endpoint.

### BMS diagnostics — `/bms`

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/bms/status` | Read BMS telemetry/connectivity status. |
| `GET` | `/bms/frames` | Read recent raw frames; accepts `limit` and optional `protocol`. |
| `GET` | `/bms/frames/stats` | Read raw-frame buffer statistics. |

## Development

### Frontend production build

Run from `frontend/`:

```bash
npm ci
npm run build
```

Vite writes the production build to `frontend/dist/`.

### Focused backend notification test

Run from `backend/`:

**Windows PowerShell**

```powershell
$env:PYTHONPATH = (Get-Location).Path
python tests\test_alert_notifications.py
```

**macOS/Linux**

```bash
PYTHONPATH=. python tests/test_alert_notifications.py
```

The repository does not currently define a CI workflow or a full backend test
suite; the build-status badge above reflects that.

## Contributing

Contributions are welcome. Before opening a pull request:

1. Check existing issues or open one to discuss substantial changes.
2. Create a focused branch from the default branch.
3. Keep changes scoped, document user-visible behavior, and avoid committing
   credentials, database files, build output, or generated data.
4. Run the focused backend test for backend changes and `npm run build` for
   frontend changes.
5. Open a pull request with a concise summary, motivation, verification steps,
   and screenshots for user-interface changes where useful.

Please include enough context for maintainers to reproduce bugs. There is no
separate `CONTRIBUTING.md` or code-of-conduct file in the repository yet.

## License

There is currently no `LICENSE` file in this repository. Until the maintainers
add one, do not assume that the source code is available under an open-source
license or that redistribution and modification are permitted. Contact the
repository maintainers for permission or licensing clarification.

## Troubleshooting

### The dashboard cannot reach the API

- Confirm the backend is running at `http://127.0.0.1:8000/`.
- Confirm the frontend's `VITE_API_URL` points to the backend if it is not on
  the same host and port.
- Restart Vite after changing `frontend/.env`.
- Check the browser developer console and backend terminal for the failing URL
  or error response.

### `GET /telemetry/latest` returns HTTP 503

This is expected before the first telemetry snapshot. Start the bridge or send
a valid request to `/telemetry/ingest` or `/telemetry/ingest/raw`. With the
PostgreSQL backend, also verify that telemetry has been persisted.

### Raw telemetry returns HTTP 401 or 503

- HTTP `401`: the `X-API-Key` header is missing or does not match `TWIN_API_KEY`.
- HTTP `503`: `TWIN_API_KEY` is not configured in the backend environment.
- Restart the backend after editing `backend/.env`.

### Database errors mention a missing table or connection

- For a new local database, run the `init_db()` command from the
  [installation section](#4-configure-and-initialize-the-backend).
- For PostgreSQL, confirm `DATABASE_BACKEND=postgresql`, the `DATABASE_URL`,
  network access, and database permissions. The Windows launcher scripts also
  select the PostgreSQL backend.
- Back up existing data before schema changes; `init_db()` does not migrate
  existing columns.

### WhatsApp alerts are not delivered

- Check that both `CALLMEBOT_API_KEY` and `CALLMEBOT_PHONE` are set correctly.
- Confirm the backend has outbound network access to CallMeBot.
- Review backend logs for configuration, connection, or provider rejection
  errors.
- Confirm a telemetry reading at or below 24.85 V has been received. After an
  alert, voltage must rise above 24.85 V before the same alert can be sent
  again.

### Passport data is unavailable

Passport and pack-session routes depend on the remote Afterlife API. Verify
`AFTERLIFE_API_BASE_URL`, internet access, and the provider's availability.

### Frontend build fails

Check `node --version` and use Node.js 20.19+ or 22.12+, then run `npm ci` from
`frontend/` and retry `npm run build`.

### Hardware does not appear connected

Check BMS/RS485 wiring, baud rate, device power, Wi-Fi access, API URL, and the
device API key. `GET /bms/status` reports whether the backend has received
telemetry; it does not independently verify every hardware connection.
