## Elderly Fall Prevention & Posture Monitoring System

## Overview

チーム共通のAI Coding環境: [日本語利用ガイド](docs/agent-coding/README.md) · [現行実装の調査](docs/agent-coding/investigation.md) · [ツール別対応・検証](docs/agent-coding/tool-support.md)

開発Taskの準備: [開発手順](docs/development/workflow.md) · [設計Template](docs/templates/README.md) · [自動化の構成・導入](docs/automation/README.md)

This system detects falls and posture deterioration in elderly individuals in real time using IoT sensors and a deep learning CNN model. When a fall is detected, an instant alert is pushed to the nurse dashboard through MQTT over WebSocket.

The architecture minimizes processing overhead and communication latency by keeping the device lightweight and decoupling components through an MQTT broker:

```
IoT Device (ESP32-C3) → MQTT Broker → AI Inference Server (FastAPI) → MQTT Broker → Web App (Next.js) → Nurse Dashboard
```

> Created: 2026-05-23 | Version: V1.0

## Team

| Name | Role | Responsibilities |
| --- | --- | --- |
| **Kyi Pyar Hlaing** | PM + Web Developer | Next.js dashboard, API integration, GitHub management |
| **Kyaw Htin Hein** | AI Lead | PyTorch CNN model, API inference server, dataset processing, AWS deploy |
| **Win Htut Oo** | IoT Engineer | ESP32-C3 firmware, MPU6050 sensor, MQTT pipeline, AWS deploy |

## System Architecture

### Data Flow Diagram

```
+------------------------------------+
| IoT Device (ESP32-C3 + MPU6050)    |
|  - 50 Hz samples, EMA smoothing    |
|  - 100-sample batch (2 s)          |
|  - MQTT publish                    |
+-----------------+------------------+
                  |
                  | fall/{DEVICE_ID}/data (QoS 0)
                  v
+------------------------------------+
| MQTT Broker (Mosquitto)            |
|  - 1883: TCP (devices, AI server)  |
|  - 9001: WebSocket (browser)       |
+----+--------------------------+----+
     | fall/+/data              | fall/+/events (QoS 1)
     v                          v
+---------------------------+  +-----------------------------------+
| AI Inference Server       |  | Browser (Nurse Dashboard)         |
| FastAPI + PyTorch 1D-CNN  |  | Next.js App Router + Clerk auth   |
|  - JSON validation        |  |  - realtime alarm banner / audio  |
|  - per-device buffer      |  |  - device / staff / elder /       |
|  - 100-sample window      |  |    response management            |
|  - scaler + CPU inference |  +-----------------+-----------------+
|  - result / log publish   |                    |
+---------------------------+                    | REST API / Prisma
                                                 v
                                   +-----------------------------+
                                   | Next.js API Routes +        |
                                   | Prisma / PostgreSQL         |
                                   +-----------------------------+
```

### Sequence Diagram

```
[ESP32 Device]      [MQTT Broker]       [FastAPI (AI)]        [Next.js API]        [Dashboard]
     │                    │                    │                    │                    │
     ├─ 50Hz sampling     │                    │                    │                    │
     ├─ batch 100 pts ───►│                    │                    │                    │
     │  fall/{id}/data    ├─ deliver ─────────►│                    │                    │
     │                    │                    ├─ validate/buffer   │                    │
     │                    │                    ├─ window + scaler   │                    │
     │                    │                    ├─ CNN inference     │                    │
     │                    │◄─ publish event ───┤                    │                    │
     │                    │  fall/{id}/events  │                    │                    │
     │                    ├─ WebSocket ───────────────────────────────────────────────►│
     │                    │  (fall/+/events)   │                    │                    │
     │                    │                    │                    ├─ credentials API ─┤
     │                    │                    │                    ├─ save response ────┤
     │                    │                    │                    │   (Prisma/DB)       │
     │                    │                    │                    │                    ├─ Alarm banner/audio
```

---

## How Each Component Works

### ① IoT Device → MQTT Broker

The ESP32-C3 reads raw sensor values and publishes them directly to the MQTT broker — **no heavy processing on the device**.

- **Hardware:** Seeed Studio XIAO ESP32-C3 + MPU6050 (3-axis accelerometer + gyroscope)
- **Sampling:** 50 Hz × 100 samples = 2-second batches
- **Protocol:** MQTT over Wi-Fi
- **Publish topic:** `fall/{DEVICE_ID}/data` (QoS 0, JSON)
- **Status topic:** `fall/{DEVICE_ID}/status` (`online` / LWT `offline`, retained)
- **Payload:** `device_id`, `ts`, `ts_ms`, `boot_ms`, `tz_offset_sec`, and `samples[]` (`t`, `ax`, `ay`, `az`, `gx`, `gy`, `gz`)
- **Wi-Fi:** `WIFI_NETWORKS` in `config.h` can hold multiple `{SSID, password, broker host}` entries for different locations (e.g. school / home)
- **Firmware:** PlatformIO (Arduino framework), see [ESP32 firmware README](main/iot/esp32/README.md)

### ② MQTT Broker (Mosquitto)

- **1883/TCP:** devices publish sensor data; the AI server subscribes to `fall/+/data`
- **9001/WebSocket:** browsers subscribe to `fall/+/events`
- Local development broker allows anonymous access, so it is bound to `127.0.0.1` by default. For a real device on a LAN, see the ESP32 README.

### ③ AI Inference Server (FastAPI)

The AI server subscribes to sensor batches, validates them, and runs CPU inference with a 1D-CNN model — all **in memory**.

- **Input:** JSON batches of 100 samples from `fall/+/data`
- **Validation:** schema/size checks, UTC timestamp conversion, topic/device-code matching, continuity checks
- **Device API (optional):** checks whether `DEVICE_ID` is registered and ACTIVE
- **Windowing:** per-device 100-sample windows (step 50)
- **Preprocessing:** scaler loaded from artifacts, transformed to NCL tensor
- **Inference:** PyTorch 1D-CNN on CPU, threshold 0.5 → `"fall"` or `"normal"`
- **Output:** `fall/{device_code}/events` (QoS 1, retain off)

```json
{
  "event_id": "uuid",
  "device_code": "ESP32-001",
  "result": "fall",
  "detected_at": "2026-06-18T08:00:00.000Z",
  "model_version": "cnn-v1",
  "score": 0.93
}
```

- **HTTP health only:** `GET /health/live`, `GET /health/ready`, `GET /health/input` on port 8000. There is no sensor HTTP POST endpoint.
- **Model artifacts:** `main/ai/artifacts/sisfall_model/best_1dcnn_pytorch.pth` and `scaler.pkl` (not tracked in Git) are required at startup.

### ④ Web App (Next.js) → Dashboard

- **Auth:** Clerk (staff sign-in, invitations, webhooks)
- **Data:** Prisma + PostgreSQL (`User`, `Elder`, `Device`, `DeviceAssignment`, `DeviceOperationLog`, `ResponseRecord`, `ServerLog`)
- **Realtime receiving:** the browser fetches short-lived MQTT credentials from `/api/realtime/credentials` (staff-only) and connects directly to the broker over WebSocket (`fall/+/events`)
- **Alarm:** on a `fall` event the dashboard shows a red alarm banner and plays a Web Audio alarm tone
- **Management:** staff, elder, device assignment/replacement, and response record pages
- **REST APIs:** `main/web/src/app/api/**` (validated with Zod, guarded by `requireStaff` / `requireRole`)

---

## 🛠️ Tech Stack

| Layer | Technology |
| --- | --- |
| IoT Device | Seeed Studio XIAO ESP32-C3 + MPU6050 (PlatformIO / Arduino) |
| Messaging | Eclipse Mosquitto (MQTT 3.1.1, MQTT over WebSocket) |
| AI Inference | FastAPI + PyTorch 1D-CNN (CPU) + scikit-learn scaler |
| Web App | Next.js 15 (App Router, React 19) + Clerk + Prisma + PostgreSQL |
| Web Realtime | MQTT.js over WebSocket (`fall/+/events`) |
| Container | Docker Compose (AI, Web, MQTT Broker, PostgreSQL) |
| CI | GitHub Actions (Web lint/Biome/build, Prisma migration sync, Ruff, ESP32 firmware build) |
| Task Management | GitHub Projects |
| Communication | Microsoft Teams |

---

## 📁 Project Structure

```
ccc_project_2026/
├── main/
│   ├── ai/                    # FastAPI inference server
│   │   ├── app/               # core / integrations / processing / domain
│   │   ├── artifacts/         # manifest and model compatibility fixtures
│   │   ├── scripts/known_io/  # known_io generation scripts
│   │   └── pyproject.toml, uv.lock
│   ├── web/                   # Next.js 15 app (App Router)
│   │   ├── prisma/            # schema, migrations, seed.ts
│   │   └── src/
│   │       ├── app/           # routes and API handlers
│   │       ├── features/      # dashboard, device/elder/staff/response, realtime, alarm
│   │       └── shared/        # UI, auth, env, prisma helpers
│   ├── iot/
│   │   ├── esp32/             # ESP32-C3 firmware (PlatformIO)
│   │   └── mock-data/         # synthetic MQTT telemetry tools
│   ├── broker/                # mosquitto.conf (dev)
│   └── docs/                  # architecture.md, final_report.pdf
├── docs/                      # design docs, templates, agent-coding guides
├── .github/workflows/         # build / lint CI
└── docker-compose.yml
```

---

## 🚀 Getting Started

### Prerequisites

- Python 3.11+ (AI Server)
- Node.js 20+ / pnpm 9 (Web)
- Docker + Docker Compose (recommended)
- PlatformIO + XIAO ESP32-C3 + MPU6050 (for firmware)

### 1. Clone the repo

```bash
git clone https://github.com/CCCproject2026/ccc_project_2026/
cd ccc_project_2026
```

### 2. Docker Compose (recommended)

Copy the environment templates and set Clerk keys etc.:

```bash
cp main/.env.db.example main/.env.db
cp main/ai/.env.docker.example main/ai/.env.docker
cp main/web/.env.docker.example main/web/.env.docker
# edit main/web/.env.docker: Clerk keys, STAFF_TOKEN_SECRET, DEVICE_API_TOKEN
# edit main/.env.db if you change the DB user/password
```

Place the AI model artifacts (not tracked in Git):

```bash
# main/ai/artifacts/sisfall_model/best_1dcnn_pytorch.pth
# main/ai/artifacts/sisfall_model/scaler.pkl
```

Start everything:

```bash
docker compose up -d --build
```

- Web: `http://localhost:3000`
- AI health: `http://localhost:8000/health/live` (`/health/ready`, `/health/input`)
- MQTT: `127.0.0.1:1883` (devices/AI), `127.0.0.1:9001` (browser WebSocket)
- PostgreSQL: `127.0.0.1:5433`

On startup the `migrate` service applies Prisma migrations and runs the development seed automatically. The seed is idempotent and does not overwrite records edited from the UI, so restarting Compose does not lose your changes.

The bundled broker (`main/broker/mosquitto.conf`) allows anonymous access and is for local development only. Add authentication, ACLs, and TLS before exposing it. To connect a real ESP32 on the LAN:

```bash
MQTT_BIND_ADDRESS=0.0.0.0 docker compose up -d mqtt-broker
```

Then set `MQTT_BROWSER_WS_URL` in `main/web/.env.docker` to a browser-reachable address. For production, use `wss://` and a read-only broker account (see [Web App README](main/web/README.md#docker-compose-local)).

### 3. AI Server (local without Docker)

```bash
cd main/ai
uv sync --locked
uv run --locked --env-file .env.example uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

See [AI Server README](main/ai/README.md) for configuration, model compatibility (`known_io`), and the processing pipeline.

### 4. Web App (local without Docker)

```bash
cd main/web
pnpm install
pnpm prisma:generate
pnpm dev
```

### 5. Database / Prisma

This project uses PostgreSQL with Prisma. For local development, Prisma Studio and Prisma CLI connect to Docker PostgreSQL through `localhost:5433`. Inside Docker Compose, the `web-app` container connects through `db:5432`.

```bash
docker compose up -d db
cd main/web
pnpm prisma:push
pnpm prisma:generate
pnpm prisma:seed
pnpm prisma:erd
pnpm prisma:studio
```

`pnpm prisma:generate` updates Prisma Client, and `pnpm prisma:erd` updates the schema diagram at `main/web/prisma/ERD.md`.

### 6. IoT Device (ESP32-C3)

```bash
cd main/iot/esp32
cp src/config.example.h src/config.h
# edit config.h: WIFI_NETWORKS / DEVICE_ID
pio run
pio run -t upload
pio device monitor
```

`DEVICE_ID` must match an ACTIVE device code registered in the Web device management (seed includes `ESP32-001`). For sending mock telemetry without hardware, see [mock-data README](main/iot/mock-data/README.md).

---

## Why This Architecture?

| Component | Benefit |
| --- | --- |
| **IoT Device** | No heavy libraries on device → lower CPU, memory, and battery usage |
| **MQTT Broker** | Decouples devices, AI server, and browser; supports reconnect/LWT and multiple subscribers |
| **FastAPI AI Server** | In-memory validation/windowing/inference → no disk writes, single worker avoids duplicate subscriptions |
| **Browser MQTT over WebSocket** | Real-time push to the nurse dashboard without routing every alert through the Next.js server |
| **Docker Compose** | One command starts Web, AI, MQTT Broker, and PostgreSQL with reproducible pins |

## Branch Strategy

```
main              ← stable, production-ready (PR + review required)
feature/<task>    ← one branch per task / issue
```

- Never push directly to `main`. Always open a Pull Request.
- CI runs on every PR: Web ESLint/Biome/Next build, Prisma schema↔migration sync, Python Ruff check/format, and ESP32 PlatformIO build.

## 📄 License

Graduation project — Kyi Pyar Hlaing, Kyaw Htin Hein, Win Htut Oo. All rights reserved.
