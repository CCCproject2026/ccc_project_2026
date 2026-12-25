# Web App — Developer README

Next.js 15 App Router frontend + API routes for the elderly fall monitoring dashboard. See the [root README](../../README.md) for the overall architecture and Docker Compose setup.

## Quick start

Prerequisites: Node.js 20+, pnpm 9, PostgreSQL (or Docker Compose).

```bash
cd main/web
pnpm install
pnpm prisma:generate
pnpm dev
```

The app starts at `http://localhost:3000`.

## Docker Compose (local)

From the repository root:

```bash
cp main/.env.db.example main/.env.db
cp main/ai/.env.docker.example main/ai/.env.docker
cp main/web/.env.docker.example main/web/.env.docker
# edit main/web/.env.docker: Clerk keys, STAFF_TOKEN_SECRET, DEVICE_API_TOKEN

docker compose up -d --build
```

The `migrate` service runs `prisma migrate deploy` and the development seed before `web-app` starts. The seed is idempotent and does not overwrite records edited from the UI.

The browser connects directly to the broker over WebSocket and subscribes to
`fall/+/events`; the AI server publishes results there. The bundled broker accepts
anonymous `ws://` connections. The Web image runs with `NODE_ENV=production`, so the
local `main/web/.env.docker.example` explicitly opts in:

```env
MQTT_BROWSER_WS_URL=ws://localhost:9001
MQTT_BROWSER_ALLOW_INSECURE=true
MQTT_BROWSER_USERNAME=
MQTT_BROWSER_PASSWORD=
```

`MQTT_BROWSER_ALLOW_INSECURE` only has an effect when it is exactly `true`.
Keep it unset or false in production.

For production, use an authenticated, read-only broker account and `wss://`:

```env
MQTT_BROWSER_WS_URL=wss://mqtt.example.com:9001
MQTT_BROWSER_USERNAME=web-readonly
MQTT_BROWSER_PASSWORD=<secret>
# MQTT_BROWSER_ALLOW_INSECURE is unset or false
```

The local broker exposes `127.0.0.1:1883` and `127.0.0.1:9001` only. To connect a
real device or a browser on another PC, follow
[the mock-data guide](../iot/mock-data/README.md#実機で試す場合), publish the
broker ports to the LAN, and set `MQTT_BROWSER_WS_URL` in `main/web/.env.docker`
to the browser-reachable broker address before starting Compose.

The bundled `main/broker/mosquitto.conf` allows anonymous access and is for local
development only; add authentication, ACLs, and TLS before exposing it to a LAN or
the internet.

## Environment

Copy `.env.example` to `.env` and set:

- `DATABASE_URL` — PostgreSQL connection string
- `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY` / `CLERK_SECRET_KEY` / `CLERK_WEBHOOK_SECRET` — Clerk keys
- `STAFF_TOKEN_SECRET` — 32-byte base64 secret
- `DEVICE_API_TOKEN` — shared Bearer token for the AI Device API (32+ chars)
- `APP_URL` — public URL used in invitation links (optional in development)
- `MQTT_BROWSER_WS_URL` — broker WebSocket URL the browser connects to (`wss://` in production)
- `MQTT_BROWSER_USERNAME` / `MQTT_BROWSER_PASSWORD` — read-only account for `fall/+/events` (required in production)
- `MQTT_BROWSER_ALLOW_INSECURE` — local Docker only; allows `ws://` and anonymous access when exactly `true`
- `API_BASE_URL` — optional API prefix override
- `BOOTSTRAP_NURSE_*` — local-only values for `pnpm bootstrap:nurse`

Required variables are validated at startup (`src/shared/lib/env.ts`).

## Scripts

| Command | Purpose |
| --- | --- |
| `pnpm dev` | Start Next.js in development |
| `pnpm build` / `pnpm start` | Production build / start |
| `pnpm lint` | ESLint (`eslint src`) |
| `pnpm biome:check` / `pnpm biome:write` | Biome check / auto-fix |
| `pnpm prisma:generate` | Generate Prisma Client |
| `pnpm prisma:push` | Push schema to local PostgreSQL |
| `pnpm prisma:seed` | Seed development data |
| `pnpm prisma:studio` | Open Prisma Studio |
| `pnpm prisma:erd` | Regenerate `prisma/ERD.md` |
| `pnpm prisma:validate` | Validate `schema.prisma` |
| `pnpm staff:reconcile-cancelled` | Revoke invitations for cancelled staff (Heroku Scheduler, every 10 min) |
| `pnpm staff:reconcile-deleted` | Reconcile staff whose Clerk user was deleted |
| `pnpm bootstrap:nurse` | Local-only nurse bootstrap (refuses production/Heroku) |

## Folder map

- `src/app/` — App Router pages and API routes
  - `(authenticated)/` — dashboard, devices, elders, staff, response, profile pages
  - `login/`, `sign-up/`, `account-status/` — auth and account status screens
  - `api/` — REST route handlers (staff, devices, elders, response-records, realtime, Clerk webhook)
- `src/features/` — feature modules (UI, hooks, API clients, server services, schemas)
  - `alarm/` — Web Audio alarm sound and controller
  - `auth/`, `profile/`, `staff-management/`, `elder-management/`, `device-management/`, `response/`
  - `dashboard/` — dashboard pages, resident detail, data services
  - `realtime/` — MQTT over WebSocket receiver, event parser, broker credentials
- `src/shared/` — shared layout, UI components, validation schemas, auth/env/prisma helpers
- `src/middleware.ts` — Clerk middleware and public-route allowlist
- `prisma/` — schema, migrations, seed, ERD
- `scripts/` — operational scripts (bootstrap, reconciliation)

## Auth and API conventions

- Every API handler calls `requireStaff()` or `requireRole("NURSE")` (`src/shared/lib/auth.ts`) unless it is a public route.
- `/api/devices/by-code/[deviceCode]` uses `requireDeviceToken` (Bearer `DEVICE_API_TOKEN`) for the AI server, not staff cookies.
- `/api/webhooks/clerk` verifies Svix signatures before updating the database.
- Public routes are explicitly allowlisted in `src/middleware.ts`.
- Requests are validated with Zod schemas colocated under each feature's `schemas/`.
- Realtime browser credentials are issued only to ACTIVE staff by `GET /api/realtime/credentials`; in production they require `wss://` and a non-anonymous account.

## Realtime receiver notes

- Device assignments refresh every 30 seconds while the dashboard is visible, and immediately when the tab regains focus.
- Unhandled alerts merge by device code **and resident**. If a device is reassigned, a fall for the new resident creates a separate alert and rings the alarm instead of merging into the previous resident's alert.
- Unassigned alerts can still be completed later when a result for the same device identifies a resident.

## AI Device API

`GET /api/devices/by-code/{deviceCode}` returns `{ device_code, status }` only. Unauthorized requests get 401; after authentication, malformed codes or unknown devices get 404. Responses use `Cache-Control: no-store`. See the [Device API contract](../../docs/contracts/device-api/README.md) and OpenAPI spec.

## Related docs

- [AI Server README](../ai/README.md)
- [ESP32 firmware README](../iot/esp32/README.md)
- [Realtime receiving design](../../docs/detailed_design/web/03_AI判定結果の受信詳細設計.md)
- [Alarm and response record design](../../docs/detailed_design/web/04_アラーム・対応記録詳細設計.md)
