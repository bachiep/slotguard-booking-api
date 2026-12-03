# SlotGuard v2.2.0 — Load, Concurrency Curve & Idempotency Benchmark Report

Reproducible async load, stepped concurrency degradation curve, and idempotent replay benchmark measured against a live `uvicorn` HTTP server backed by an isolated SQLite WAL database on an ephemeral port using [`benchmarks/run_load_benchmark.py`](../benchmarks/run_load_benchmark.py). Machine-readable output is committed at [`docs/benchmark_results.json`](benchmark_results.json).

## Reproduction Commands

```bash
# Windows (PowerShell)
.\.venv\Scripts\python benchmarks/run_load_benchmark.py --json-out docs/benchmark_results.json

# Linux / macOS
.venv/bin/python benchmarks/run_load_benchmark.py --json-out docs/benchmark_results.json

# Against a live Docker Compose stack (PostgreSQL 16 + Redis 7, as run in CI docker-smoke)
python3 benchmarks/run_load_benchmark.py --base-url http://127.0.0.1:8102
```

The harness automatically:
1. Provisions a temporary directory with an isolated SQLite WAL database (`PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;`).
2. Applies `alembic upgrade head` (`0001 -> 0005`) and seeds baseline demo accounts (`scripts/seed_demo.py`).
3. Boots a live `uvicorn slotguard.main:app` subprocess on `127.0.0.1:<ephemeral_port>` with elevated rate-limit budgets (`10000` req/min) to measure application/database throughput without hitting `429` throttling.
4. Captures both client end-to-end latency and per-response server ASGI duration (`X-Response-Time-Ms`) to isolate **Client-Side Queuing + Socket Overhead (`queuing_p95 = max(0, client_p95 - server_p95)`)** across concurrency steps.

---

## 1. Scenario Suite Summary (Windows 11 · Python 3.13.7 · SQLite WAL · Live Uvicorn TCP)

| Scenario | Concurrency & Target | HTTP Breakdown | Throughput | Client p50 / p95 / p99 | Server p50 / p95 | Queuing p95 | Correctness Invariant |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| **A: Double-Booking Race Burst** | `100` concurrent `POST /bookings` on identical `(resource_id, [14:00, 15:00))` | `1 x 201`, `99 x 409` | **92.5 req/s** (`1.081s`) | `690.58` / `1022.06` / `1053.42 ms` | `398.71` / `801.90 ms` | `220.16 ms` | **0 double-bookings** (`1` `HOLD` committed) |
| **B: Distinct-Slot Throughput** | `60` concurrent `POST /bookings` across `5` resources × `12` hourly slots | `60 x 201` | **33.1 req/s** (`1.812s`) | `990.61` / `1657.48` / `1726.21 ms` | `35.16` / `63.02 ms` | `1594.46 ms` | **60 / 60** unique slots reserved cleanly |
| **C: Concurrent Webhook Replays** | `30` concurrent identical signed `POST /webhooks/payment` deliveries | `30 x 200` (`1 processed`, `29 already_processed`) | **47.7 req/s** (`0.629s`) | `392.85` / `566.70` / `598.86 ms` | `16.49` / `54.17 ms` | `512.53 ms` | **1** `CONFIRMED` booking, **1** `OutboxNotification` row |
| **D: Stepped Concurrency Load Curve** | `c in [1, 10, 25, 60, 100]` (`196` total requests across `10` isolated resources) | `196 x 201` | **54.8 req/s** (`3.576s`) | `691.58` / `1318.82` / `1478.66 ms` | `45.49` / `787.47 ms` | `531.35 ms` | **196 / 196** unique slots reserved across curve |
| **E: 25-Way `Idempotency-Key` Replay Burst** | `25` concurrent identical `POST /bookings` with same `Idempotency-Key` + `1` mutated probe | `25 x 201` + `1 x 409` (`IDEMPOTENCY_KEY_CONFLICT`) | **58.5 req/s** (`0.427s`) | `302.38` / `389.15` / `391.80 ms` | `15.11` / `23.75 ms` | `365.40 ms` | **1** `HOLD` row created, **24** `X-Idempotent-Replay: true` |

---

## 2. Scenario D — Stepped Concurrency Degradation Curve (`c = 1 -> 100`)

Each step distributes `c` concurrent `POST /api/v1/bookings` requests round-robin across `10` isolated resources on a dedicated UTC calendar day, comparing client-observed wall time against `RequestContextMiddleware`'s `X-Response-Time-Ms` header:

| Concurrency (`c`) | Requests | HTTP Statuses | Throughput (`req/s`) | Client `p50` | Client `p95` | Client `p99` | Server Handler `p50` | Server Handler `p95` | Client Queuing Delay `p95` (`client_p95 - server_p95`) |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`1`** | `1` | `1 x 201` | **52.1 req/s** | `19.10 ms` | `19.10 ms` | `19.10 ms` | `10.88 ms` | `10.88 ms` | **`8.22 ms`** |
| **`10`** | `10` | `10 x 201` | **60.1 req/s** | `89.00 ms` | `151.51 ms` | `151.51 ms` | `17.45 ms` | `41.45 ms` | **`110.06 ms`** |
| **`25`** | `25` | `25 x 201` | **60.7 req/s** | `257.06 ms` | `367.91 ms` | `379.50 ms` | `21.35 ms` | `25.78 ms` | **`342.13 ms`** |
| **`60`** | `60` | `60 x 201` | **42.0 req/s** | `777.69 ms` | `1242.02 ms` | `1337.36 ms` | `31.58 ms` | `48.48 ms` | **`1193.54 ms`** |
| **`100`** | `100` | `100 x 201` | **64.6 req/s** | `900.07 ms` | `1374.30 ms` | `1478.66 ms` | `390.21 ms` | `830.90 ms` | **`543.40 ms`** |

### Server-Side Telemetry Snapshot (`GET /api/v1/metrics/summary`)

| Metric | Measured Value |
| :--- | :--- |
| `requests.total` | `428` (`2xx=328`, `4xx=100`, `5xx=0`) |
| `bookings.holds_created` | `258` (`1` Scenario A + `60` Scenario B + `196` Scenario D + `1` Scenario E) |
| `bookings.idempotent_replays` | `24` (`24` concurrent replays in Scenario E) |
| `bookings.conflicts_blocked_409` | `99` (`99` overlapping slot contenders blocked in Scenario A) |
| `webhooks.verified` / `processed` / `idempotent_replays` / `rejected` | `30` / `1` / `29` / `0` |
| Server Handler Latency (`p50` / `p95` across all `428` requests) | `48.48 ms` / `760.73 ms` |

---

## 3. Engineering Analysis

1. **Decomposing Client Tail Latency vs. Server Handler Time (`c = 1 -> 100`):**
   - At `c = 1`, server execution takes `10.88 ms` (`JWT` verification + resource `SELECT` + overlap index scan + `INSERT` commit) with only `8.22 ms` of loopback HTTP/socket overhead.
   - From `c = 10` to `c = 60`, server handler `p50` stays fast (`17.45 ms -> 31.58 ms`), while `queuing_p95` grows from `110.06 ms` to `1193.54 ms` as single-worker Uvicorn schedules socket reads and `httpx` connection pools dispatch bursts over the event loop.
   - At `c = 100` (`10` concurrent requests per `resource_id`), all 100 requests enter ASGI `RequestContextMiddleware` concurrently and queue on `ResourceLockManager` (`asyncio.Lock(resource_id)`) + SQLite's single-writer WAL lock *inside* the middleware timer, shifting wait time into `server_p95` (`830.90 ms`) while total throughput reaches `64.6 req/s` with zero `5xx` or lock timeouts.
2. **SQLite WAL Single-Writer vs. PostgreSQL 16 Row-Level `FOR UPDATE`:**
   - Even across 10 independent `resource_id` locks, SQLite serializes `COMMIT` flushes at the database file level. In Docker / CI `docker-smoke` (`postgresql+psycopg` on PostgreSQL 16), `BookingRepository.lock_resource_for_booking()` acquires row-level `SELECT ... FOR UPDATE` locks per resource row, allowing independent resources to commit in parallel across multiple Uvicorn workers.
3. **Serialized & Savepoint-Safe `Idempotency-Key` Replay (Scenario E):**
   - Without `Idempotency-Key`, retrying `POST /api/v1/bookings` after a client network timeout hits `409 SLOT_OVERLAP` against the client's own newly created `HOLD`.
   - Under a 25-way simultaneous same-key burst, `BookingService` rolls back stale pre-lock read snapshots inside `ResourceLockManager`, checks `(user_id, idempotency_key)` before `has_active_overlap`, and wraps `(Booking, BookingIdempotencyKey)` insertion in a nested savepoint (`begin_nested()`) so strictly `1` `HOLD` row is inserted, `24` contenders replay `201 Created` (`X-Idempotent-Replay: true`) in `15.11 ms` server `p50`, and payload tampering with a reused key fails fast with `409 IDEMPOTENCY_KEY_CONFLICT`.
