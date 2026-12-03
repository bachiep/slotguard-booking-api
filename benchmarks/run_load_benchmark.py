"""Reproducible async load, stepped concurrency curve, and idempotency benchmark suite."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

CONCURRENCY_STEPS: tuple[int, ...] = (1, 10, 25, 60, 100)


@dataclass(frozen=True, slots=True)
class ScenarioStats:
    """Measured throughput, status breakdown, client/server latency, and queuing delay."""

    name: str
    total_requests: int
    status_counts: dict[str, int]
    elapsed_seconds: float
    rps: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    min_ms: float
    max_ms: float
    server_p50_ms: float
    server_p95_ms: float
    queuing_p95_ms: float
    assertions_passed: bool
    notes: str


@dataclass(frozen=True, slots=True)
class ConcurrencyStepStats:
    """Per-step load curve metrics isolating server handler time vs client queuing delay."""

    concurrency: int
    total_requests: int
    status_counts: dict[str, int]
    elapsed_seconds: float
    rps: float
    client_p50_ms: float
    client_p95_ms: float
    client_p99_ms: float
    server_p50_ms: float
    server_p95_ms: float
    queuing_p95_ms: float
    assertions_passed: bool


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = min(len(sorted_values) - 1, max(0, math.ceil(pct * len(sorted_values)) - 1))
    return round(sorted_values[idx], 2)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _extract_server_ms(response: httpx.Response) -> float:
    raw = response.headers.get("X-Response-Time-Ms")
    if raw is None:
        return 0.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0.0


def _summarize(
    name: str,
    statuses: list[int],
    client_latencies_ms: list[float],
    server_latencies_ms: list[float],
    elapsed_seconds: float,
    *,
    assertions_passed: bool,
    notes: str,
) -> ScenarioStats:
    sorted_client = sorted(client_latencies_ms)
    sorted_server = sorted(server_latencies_ms)
    counts: dict[str, int] = {}
    for code in statuses:
        key = str(code)
        counts[key] = counts.get(key, 0) + 1
    total = len(statuses)
    client_p95 = _percentile(sorted_client, 0.95)
    server_p95 = _percentile(sorted_server, 0.95)
    return ScenarioStats(
        name=name,
        total_requests=total,
        status_counts=dict(sorted(counts.items())),
        elapsed_seconds=round(elapsed_seconds, 3),
        rps=round(total / elapsed_seconds, 1) if elapsed_seconds > 0 else 0.0,
        p50_ms=_percentile(sorted_client, 0.50),
        p95_ms=client_p95,
        p99_ms=_percentile(sorted_client, 0.99),
        min_ms=round(sorted_client[0], 2) if sorted_client else 0.0,
        max_ms=round(sorted_client[-1], 2) if sorted_client else 0.0,
        server_p50_ms=_percentile(sorted_server, 0.50),
        server_p95_ms=server_p95,
        queuing_p95_ms=round(max(0.0, client_p95 - server_p95), 2),
        assertions_passed=assertions_passed,
        notes=notes,
    )


def _summarize_step(
    concurrency: int,
    statuses: list[int],
    client_latencies_ms: list[float],
    server_latencies_ms: list[float],
    elapsed_seconds: float,
    *,
    assertions_passed: bool,
) -> ConcurrencyStepStats:
    sorted_client = sorted(client_latencies_ms)
    sorted_server = sorted(server_latencies_ms)
    counts: dict[str, int] = {}
    for code in statuses:
        key = str(code)
        counts[key] = counts.get(key, 0) + 1
    total = len(statuses)
    client_p95 = _percentile(sorted_client, 0.95)
    server_p95 = _percentile(sorted_server, 0.95)
    return ConcurrencyStepStats(
        concurrency=concurrency,
        total_requests=total,
        status_counts=dict(sorted(counts.items())),
        elapsed_seconds=round(elapsed_seconds, 3),
        rps=round(total / elapsed_seconds, 1) if elapsed_seconds > 0 else 0.0,
        client_p50_ms=_percentile(sorted_client, 0.50),
        client_p95_ms=client_p95,
        client_p99_ms=_percentile(sorted_client, 0.99),
        server_p50_ms=_percentile(sorted_server, 0.50),
        server_p95_ms=server_p95,
        queuing_p95_ms=round(max(0.0, client_p95 - server_p95), 2),
        assertions_passed=assertions_passed,
    )


async def _wait_for_health(
    client: httpx.AsyncClient,
    timeout_seconds: float = 15.0,
) -> dict[str, object]:
    deadline = time.perf_counter() + timeout_seconds
    while time.perf_counter() < deadline:
        try:
            resp = await client.get("/api/v1/health")
            if resp.status_code == 200:
                return dict(resp.json())
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.15)
    raise RuntimeError("Timed out waiting for Uvicorn benchmark server health check.")


async def _prepare_database(database_url: str) -> None:
    from scripts.seed_demo import seed_demo_data

    from slotguard.core.database import create_engine_and_sessionmaker

    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(REPO_ROOT),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    engine, session_maker = create_engine_and_sessionmaker(database_url)
    try:
        async with session_maker() as session:
            await seed_demo_data(session)
    finally:
        await engine.dispose()


async def _login(client: httpx.AsyncClient, email: str, password: str) -> str:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    resp.raise_for_status()
    return str(resp.json()["access_token"])


async def _run_benchmarks(base_url: str) -> dict[str, object]:
    limits = httpx.Limits(max_connections=150, max_keepalive_connections=150)
    async with httpx.AsyncClient(
        base_url=base_url,
        limits=limits,
        timeout=httpx.Timeout(30.0),
    ) as client:
        health_info = await _wait_for_health(client)

        owner_token = await _login(client, "owner@slotguard.dev", "Owner@1234")
        member_token = await _login(client, "member@slotguard.dev", "Member@1234")
        owner_headers = {"Authorization": f"Bearer {owner_token}"}
        member_headers = {"Authorization": f"Bearer {member_token}"}

        run_tag = str(int(time.time() * 1000))[-8:]

        # Provision 10 isolated benchmark resources (10 x 12 hourly slots = 120 slots/day)
        all_resource_ids: list[int] = []
        for idx in range(1, 11):
            res = await client.post(
                "/api/v1/resources",
                json={
                    "name": f"Benchmark Court {idx} [{run_tag}]",
                    "resource_type": "SPORTS_COURT",
                    "description": "Load benchmark resource",
                    "capacity": 4,
                    "hourly_rate_cents": 3000,
                    "open_time": "08:00:00",
                    "close_time": "20:00:00",
                    "slot_duration_minutes": 60,
                },
                headers=owner_headers,
            )
            res.raise_for_status()
            all_resource_ids.append(int(res.json()["id"]))

        bench_resource_ids = all_resource_ids[:5]
        bench_date = datetime.now(UTC).date() + timedelta(days=10)
        race_date = bench_date + timedelta(days=1)

        # Scenario A: 100-request double-booking race burst on one identical slot
        race_payload = {
            "resource_id": bench_resource_ids[0],
            "start_time": f"{race_date.isoformat()}T14:00:00Z",
            "end_time": f"{race_date.isoformat()}T15:00:00Z",
            "notes": "Scenario A contention race",
        }

        async def _post_race() -> tuple[int, dict[str, object], float, float]:
            t0 = time.perf_counter()
            r = await client.post("/api/v1/bookings", json=race_payload, headers=member_headers)
            dt = (time.perf_counter() - t0) * 1000.0
            return r.status_code, r.json(), dt, _extract_server_ms(r)

        t_a0 = time.perf_counter()
        results_a = await asyncio.gather(*(_post_race() for _ in range(100)))
        elapsed_a = time.perf_counter() - t_a0

        statuses_a = [item[0] for item in results_a]
        client_lat_a = [item[2] for item in results_a]
        server_lat_a = [item[3] for item in results_a]
        winners_a = [item[1] for item in results_a if item[0] == 201]
        assert len(winners_a) == 1, f"Expected strictly 1 winner in Scenario A, got {statuses_a}"
        assert statuses_a.count(409) == 99, (
            f"Expected strictly 99 conflicts in Scenario A, got {statuses_a}"
        )
        winner_booking_id = int(winners_a[0]["id"])

        stats_a = _summarize(
            "A: 100-Request Double-Booking Race Burst",
            statuses_a,
            client_lat_a,
            server_lat_a,
            elapsed_a,
            assertions_passed=True,
            notes="1 x 201 HOLD Created, 99 x 409 Conflict Blocked, 0 double-bookings",
        )

        # Scenario B: 60 concurrent distinct-slot bookings across 5 resources x 12 hourly slots
        distinct_payloads = [
            {
                "resource_id": res_id,
                "start_time": f"{bench_date.isoformat()}T{hour:02d}:00:00Z",
                "end_time": f"{bench_date.isoformat()}T{hour + 1:02d}:00:00Z",
                "notes": "Scenario B distinct slot",
            }
            for res_id in bench_resource_ids
            for hour in range(8, 20)
        ]
        assert len(distinct_payloads) == 60

        async def _post_distinct(body: dict[str, object]) -> tuple[int, float, float]:
            t0 = time.perf_counter()
            r = await client.post("/api/v1/bookings", json=body, headers=member_headers)
            dt = (time.perf_counter() - t0) * 1000.0
            return r.status_code, dt, _extract_server_ms(r)

        t_b0 = time.perf_counter()
        results_b = await asyncio.gather(*(_post_distinct(p) for p in distinct_payloads))
        elapsed_b = time.perf_counter() - t_b0

        statuses_b = [item[0] for item in results_b]
        client_lat_b = [item[1] for item in results_b]
        server_lat_b = [item[2] for item in results_b]
        assert statuses_b.count(201) == 60, f"Expected 60 x 201 in Scenario B, got {statuses_b}"

        stats_b = _summarize(
            "B: 60 Concurrent Distinct-Slot Bookings",
            statuses_b,
            client_lat_b,
            server_lat_b,
            elapsed_b,
            assertions_passed=True,
            notes="60 x 201 HOLD Created across 5 resources x 12 slots, 0 conflicts/errors",
        )

        # Scenario C: 30 concurrent identical HMAC webhook event replays
        sign_resp = await client.post(
            "/api/v1/webhooks/demo-sign",
            json={
                "booking_id": winner_booking_id,
                "provider": "payos",
                "event_id": f"evt_bench_replay_{run_tag}",
            },
        )
        sign_resp.raise_for_status()
        signed = sign_resp.json()
        wh_headers = {
            "Content-Type": "application/json",
            "X-Webhook-Timestamp": str(signed["timestamp"]),
            "X-Webhook-Signature": str(signed["signature"]),
        }
        raw_bytes = str(signed["raw_body"]).encode("utf-8")

        async def _post_webhook() -> tuple[int, str, float, float]:
            t0 = time.perf_counter()
            r = await client.post("/api/v1/webhooks/payment", content=raw_bytes, headers=wh_headers)
            dt = (time.perf_counter() - t0) * 1000.0
            return r.status_code, str(r.json().get("status")), dt, _extract_server_ms(r)

        t_c0 = time.perf_counter()
        results_c = await asyncio.gather(*(_post_webhook() for _ in range(30)))
        elapsed_c = time.perf_counter() - t_c0

        statuses_c = [item[0] for item in results_c]
        ack_states_c = [item[1] for item in results_c]
        client_lat_c = [item[2] for item in results_c]
        server_lat_c = [item[3] for item in results_c]
        assert all(code == 200 for code in statuses_c), f"Expected 30 x 200 OK, got {statuses_c}"
        assert ack_states_c.count("processed") == 1, f"Expected 1 processed, got {ack_states_c}"
        assert ack_states_c.count("already_processed") == 29

        booking_check = await client.get(
            f"/api/v1/bookings/{winner_booking_id}",
            headers=member_headers,
        )
        booking_check.raise_for_status()
        assert booking_check.json()["status"] == "CONFIRMED"

        outbox_check = await client.get("/api/v1/outbox/recent?limit=100")
        outbox_check.raise_for_status()
        winner_outbox_rows = [
            row for row in outbox_check.json()["items"] if row["booking_id"] == winner_booking_id
        ]
        assert len(winner_outbox_rows) == 1, (
            f"Expected exact 1 outbox row for winner booking, got {len(winner_outbox_rows)}"
        )

        stats_c = _summarize(
            "C: 30 Concurrent Identical Webhook Replays",
            statuses_c,
            client_lat_c,
            server_lat_c,
            elapsed_c,
            assertions_passed=True,
            notes=(
                "30 x 200 OK (1 processed, 29 already_processed), 1 CONFIRMED booking, 1 outbox row"
            ),
        )

        # Scenario D: Stepped Concurrency Load Curve (c = 1, 10, 25, 60, 100)
        # Distribute each step's requests across 10 isolated resources on a dedicated day.
        curve_base_date = bench_date + timedelta(days=5)
        curve_steps: list[ConcurrencyStepStats] = []
        all_d_statuses: list[int] = []
        all_d_client_lat: list[float] = []
        all_d_server_lat: list[float] = []
        total_d_elapsed = 0.0

        num_res = len(all_resource_ids)
        for step_idx, concurrency in enumerate(CONCURRENCY_STEPS):
            step_date = curve_base_date + timedelta(days=step_idx)
            step_day = step_date.isoformat()
            step_payloads = [
                {
                    "resource_id": all_resource_ids[req_idx % num_res],
                    "start_time": f"{step_day}T{8 + (req_idx // num_res):02d}:00:00Z",
                    "end_time": f"{step_day}T{9 + (req_idx // num_res):02d}:00:00Z",
                    "notes": f"Scenario D c={concurrency} req={req_idx}",
                }
                for req_idx in range(concurrency)
            ]

            t_step0 = time.perf_counter()
            step_results = await asyncio.gather(*(_post_distinct(p) for p in step_payloads))
            step_elapsed = time.perf_counter() - t_step0

            step_statuses = [item[0] for item in step_results]
            step_client_lat = [item[1] for item in step_results]
            step_server_lat = [item[2] for item in step_results]
            assert step_statuses.count(201) == concurrency, (
                f"Expected {concurrency} x 201 at c={concurrency}, got {step_statuses}"
            )

            curve_steps.append(
                _summarize_step(
                    concurrency,
                    step_statuses,
                    step_client_lat,
                    step_server_lat,
                    step_elapsed,
                    assertions_passed=True,
                )
            )
            all_d_statuses.extend(step_statuses)
            all_d_client_lat.extend(step_client_lat)
            all_d_server_lat.extend(step_server_lat)
            total_d_elapsed += step_elapsed

        stats_d = _summarize(
            "D: Stepped Concurrency Load Curve (c=1,10,25,60,100)",
            all_d_statuses,
            all_d_client_lat,
            all_d_server_lat,
            total_d_elapsed,
            assertions_passed=True,
            notes=(
                "196 x 201 HOLD Created across c in [1, 10, 25, 60, 100] on 10 isolated resources"
            ),
        )

        # Scenario E: 25-Way Same-Key Idempotency Replay Burst + 1 Mutated Payload Conflict
        idem_date = curve_base_date + timedelta(days=10)
        idem_key = f"idem-bench-burst-{run_tag}"
        idem_headers = {**member_headers, "Idempotency-Key": idem_key}
        idem_payload = {
            "resource_id": bench_resource_ids[0],
            "start_time": f"{idem_date.isoformat()}T15:00:00Z",
            "end_time": f"{idem_date.isoformat()}T16:00:00Z",
            "notes": "Scenario E idempotency burst",
        }

        async def _post_idem() -> tuple[int, dict[str, object], bool, float, float]:
            t0 = time.perf_counter()
            r = await client.post("/api/v1/bookings", json=idem_payload, headers=idem_headers)
            dt = (time.perf_counter() - t0) * 1000.0
            is_replay = r.headers.get("X-Idempotent-Replay", "").lower() == "true"
            return r.status_code, r.json(), is_replay, dt, _extract_server_ms(r)

        t_e0 = time.perf_counter()
        results_e = await asyncio.gather(*(_post_idem() for _ in range(25)))
        elapsed_e = time.perf_counter() - t_e0

        statuses_e = [item[0] for item in results_e]
        bodies_e = [item[1] for item in results_e]
        replays_e = [item[2] for item in results_e]
        client_lat_e = [item[3] for item in results_e]
        server_lat_e = [item[4] for item in results_e]

        assert statuses_e.count(201) == 25, (
            f"Expected 25 x 201 in Scenario E burst, got {statuses_e}"
        )
        unique_booking_ids = {int(body["id"]) for body in bodies_e}
        assert len(unique_booking_ids) == 1, (
            f"Expected strictly 1 booking row created in Scenario E, got IDs {unique_booking_ids}"
        )
        assert replays_e.count(False) == 1 and replays_e.count(True) == 24, (
            f"Expected 1 new HOLD + 24 X-Idempotent-Replay=true, got replays={replays_e}"
        )

        # Follow-up mutated payload with the identical Idempotency-Key -> 409 Conflict
        mutated_payload = {
            **idem_payload,
            "notes": "Mutated notes triggering IDEMPOTENCY_KEY_CONFLICT",
        }
        mutated_resp = await client.post(
            "/api/v1/bookings",
            json=mutated_payload,
            headers=idem_headers,
        )
        assert mutated_resp.status_code == 409, (
            f"Expected 409 on mutated Idempotency-Key payload, got {mutated_resp.status_code}"
        )
        assert mutated_resp.headers.get("content-type", "").startswith("application/problem+json")
        assert mutated_resp.json().get("error_code") == "IDEMPOTENCY_KEY_CONFLICT", (
            f"Expected error_code=IDEMPOTENCY_KEY_CONFLICT, got {mutated_resp.json()}"
        )

        stats_e = _summarize(
            "E: 25-Way Same-Key Idempotency Replay Burst",
            statuses_e,
            client_lat_e,
            server_lat_e,
            elapsed_e,
            assertions_passed=True,
            notes=(
                "25 x 201 (1 new HOLD + 24 X-Idempotent-Replay: true, 1 DB row) "
                "+ 1 x 409 IDEMPOTENCY_KEY_CONFLICT on mutated payload"
            ),
        )

        metrics_resp = await client.get("/api/v1/metrics/summary")
        metrics_resp.raise_for_status()
        metrics_json = metrics_resp.json()
        assert int(metrics_json["bookings"]["idempotent_replays"]) >= 24, (
            f"Expected >= 24 booking idempotent replays in metrics, got {metrics_json['bookings']}"
        )

        return {
            "benchmark_version": "2.2.0",
            "measured_at_utc": datetime.now(UTC).isoformat(),
            "environment": {
                "python_version": platform.python_version(),
                "platform": platform.platform(),
                "database_dialect": health_info.get("database_dialect", "unknown"),
                "rate_limit_backend": health_info.get("rate_limit_backend", "unknown"),
            },
            "server_url": base_url,
            "scenarios": [
                asdict(stats_a),
                asdict(stats_b),
                asdict(stats_c),
                asdict(stats_d),
                asdict(stats_e),
            ],
            "load_curve": [asdict(step) for step in curve_steps],
            "idempotency_burst": {
                "concurrent_requests": 25,
                "status_201_count": 25,
                "new_holds_created": 1,
                "idempotent_replays": 24,
                "unique_booking_ids": len(unique_booking_ids),
                "mutated_payload_status": mutated_resp.status_code,
                "mutated_payload_error_code": mutated_resp.json().get("error_code"),
            },
            "metrics_summary": metrics_json,
        }


async def run_suite() -> dict[str, object]:
    """Boot disposable SQLite WAL + Uvicorn server on ephemeral port and run all scenarios."""
    with tempfile.TemporaryDirectory(prefix="slotguard_bench_", ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "slotguard_bench.db"
        database_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        await _prepare_database(database_url)

        port = _find_free_port()
        env = os.environ.copy()
        env.update(
            {
                "APP_ENV": "benchmark",
                "DATABASE_URL": database_url,
                "RATE_LIMIT_BACKEND": "memory",
                "RATE_LIMIT_AUTH_REQUESTS": "1000",
                "RATE_LIMIT_BOOKING_REQUESTS": "10000",
                "RATE_LIMIT_WEBHOOK_REQUESTS": "10000",
                "WORKER_ENABLED": "false",
                "JWT_SECRET": "benchmark-secret-key-at-least-32-chars",
                "WEBHOOK_SECRET": "benchmark-webhook-secret-32-chars",
            }
        )

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "slotguard.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            return await _run_benchmarks(f"http://127.0.0.1:{port}")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def _print_report(report: dict[str, object]) -> None:
    print("\n=== SlotGuard v2.2.0 Load, Concurrency Curve & Idempotency Benchmark Report ===")
    for item in report["scenarios"]:  # type: ignore[index]
        print(
            f"\n[{item['name']}]\n"
            f"  Requests: {item['total_requests']} | Statuses: {item['status_counts']}\n"
            f"  Elapsed:  {item['elapsed_seconds']}s | Throughput: {item['rps']} req/s\n"
            f"  Client:   p50={item['p50_ms']}ms | p95={item['p95_ms']}ms | "
            f"p99={item['p99_ms']}ms | min={item['min_ms']}ms | max={item['max_ms']}ms\n"
            f"  Server:   p50={item['server_p50_ms']}ms | p95={item['server_p95_ms']}ms | "
            f"queuing_p95={item['queuing_p95_ms']}ms\n"
            f"  Verified: {item['assertions_passed']} ({item['notes']})"
        )

    print("\n[Scenario D Breakdown — Stepped Concurrency Load Curve (10 Isolated Resources)]")
    print(
        f"  {'c':>4} | {'req/s':>8} | {'client p50':>11} | {'client p95':>11} | "
        f"{'client p99':>11} | {'server p50':>11} | {'server p95':>11} | {'queuing p95':>11}"
    )
    print("  " + "-" * 96)
    for step in report["load_curve"]:  # type: ignore[index]
        print(
            f"  {step['concurrency']:>4} | {step['rps']:>8.1f} | "
            f"{step['client_p50_ms']:>9.2f}ms | {step['client_p95_ms']:>9.2f}ms | "
            f"{step['client_p99_ms']:>9.2f}ms | {step['server_p50_ms']:>9.2f}ms | "
            f"{step['server_p95_ms']:>9.2f}ms | {step['queuing_p95_ms']:>9.2f}ms"
        )

    ms = report["metrics_summary"]  # type: ignore[index]
    print(
        "\n[Server /api/v1/metrics/summary]\n"
        f"  requests.total={ms['requests']['total']} "
        f"(2xx={ms['requests']['status_2xx']}, 4xx={ms['requests']['status_4xx']}, "
        f"5xx={ms['requests']['status_5xx']})\n"
        f"  bookings: holds_created={ms['bookings']['holds_created']}, "
        f"idempotent_replays={ms['bookings']['idempotent_replays']}, "
        f"conflicts_blocked_409={ms['bookings']['conflicts_blocked_409']}\n"
        f"  webhooks: verified={ms['webhooks']['verified']}, "
        f"processed={ms['webhooks']['processed']}, "
        f"idempotent_replays={ms['webhooks']['idempotent_replays']}, "
        f"rejected={ms['webhooks']['rejected']}\n"
        f"  server latency: p50={ms['latency_ms']['p50']}ms, p95={ms['latency_ms']['p95']}ms\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run SlotGuard v2.2 load, concurrency curve, and idempotency benchmarks."
    )
    parser.add_argument(
        "--base-url",
        default="",
        help="Run against an already-running SlotGuard API URL instead of ephemeral SQLite.",
    )
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON output.")
    parser.add_argument(
        "--json-out",
        default="",
        help="Optional path to write JSON benchmark report (e.g. docs/benchmark_results.json).",
    )
    args = parser.parse_args()

    if args.base_url:
        report = asyncio.run(_run_benchmarks(args.base_url))
    else:
        report = asyncio.run(run_suite())

    if args.json_out:
        out_path = Path(args.json_out)
        if not out_path.is_absolute():
            out_path = REPO_ROOT / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_report(report)


if __name__ == "__main__":
    main()
