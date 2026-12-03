"""Tests for v2.2.0 Idempotency-Key booking creation, race serialization, and migrations."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from httpx import AsyncClient
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from slotguard.models.booking import Booking, BookingIdempotencyKey
from slotguard.models.user import User, UserRole


async def _create_resource(
    client: AsyncClient,
    owner_headers: dict[str, str],
    *,
    name: str = "Idempotent Court A",
) -> int:
    resp = await client.post(
        "/api/v1/resources",
        json={
            "name": name,
            "resource_type": "SPORTS_COURT",
            "capacity": 4,
            "hourly_rate_cents": 4000,
            "open_time": "08:00:00",
            "close_time": "20:00:00",
            "slot_duration_minutes": 60,
        },
        headers=owner_headers,
    )
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


async def test_sequential_idempotency_key_replays_stored_booking_and_increments_metrics(
    client: AsyncClient,
    db_session: AsyncSession,
    user_factory: Callable[..., Any],
    auth_headers_factory: Callable[[User], dict[str, str]],
) -> None:
    owner = await user_factory("owner-idem-seq@example.com", role=UserRole.OWNER)
    member = await user_factory("member-idem-seq@example.com", role=UserRole.MEMBER)
    resource_id = await _create_resource(client, auth_headers_factory(owner))

    headers = {
        **auth_headers_factory(member),
        "Idempotency-Key": "idem-seq-booking-001",
    }
    first_resp = await client.post(
        "/api/v1/bookings",
        json={
            "resource_id": resource_id,
            "start_time": "2026-12-01T10:00:00Z",
            "end_time": "2026-12-01T11:00:00Z",
            "notes": "Client retry test",
        },
        headers=headers,
    )
    assert first_resp.status_code == 201
    assert "X-Idempotent-Replay" not in first_resp.headers
    first_body = first_resp.json()

    # Retry with identical logical UTC timestamps (+00:00 vs Z) and surrounding note whitespace
    replay_resp = await client.post(
        "/api/v1/bookings",
        json={
            "resource_id": resource_id,
            "start_time": "2026-12-01T10:00:00+00:00",
            "end_time": "2026-12-01T11:00:00+00:00",
            "notes": "  Client retry test  ",
        },
        headers=headers,
    )
    assert replay_resp.status_code == 201
    assert replay_resp.headers.get("X-Idempotent-Replay") == "true"
    assert replay_resp.json() == first_body

    booking_count = int((await db_session.execute(select(func.count(Booking.id)))).scalar_one())
    idem_count = int(
        (await db_session.execute(select(func.count(BookingIdempotencyKey.id)))).scalar_one()
    )
    assert booking_count == 1
    assert idem_count == 1

    metrics_resp = await client.get("/api/v1/metrics/summary")
    assert metrics_resp.status_code == 200
    bookings_metrics = metrics_resp.json()["bookings"]
    assert bookings_metrics["holds_created"] == 1
    assert bookings_metrics["idempotent_replays"] == 1
    assert bookings_metrics["conflicts_blocked_409"] == 0


async def test_idempotency_key_mutated_payload_returns_409_conflict_problem_detail(
    client: AsyncClient,
    user_factory: Callable[..., Any],
    auth_headers_factory: Callable[[User], dict[str, str]],
) -> None:
    owner = await user_factory("owner-idem-mut@example.com", role=UserRole.OWNER)
    member = await user_factory("member-idem-mut@example.com", role=UserRole.MEMBER)
    resource_1 = await _create_resource(client, auth_headers_factory(owner), name="Mut Court 1")
    resource_2 = await _create_resource(client, auth_headers_factory(owner), name="Mut Court 2")

    headers = {
        **auth_headers_factory(member),
        "Idempotency-Key": "idem-mutated-001",
    }
    initial = await client.post(
        "/api/v1/bookings",
        json={
            "resource_id": resource_1,
            "start_time": "2026-12-01T09:00:00Z",
            "end_time": "2026-12-01T10:00:00Z",
            "notes": "Original notes",
        },
        headers=headers,
    )
    assert initial.status_code == 201

    mutations = [
        {
            "resource_id": resource_1,
            "start_time": "2026-12-01T10:00:00Z",
            "end_time": "2026-12-01T11:00:00Z",
            "notes": "Original notes",
        },
        {
            "resource_id": resource_2,
            "start_time": "2026-12-01T09:00:00Z",
            "end_time": "2026-12-01T10:00:00Z",
            "notes": "Original notes",
        },
        {
            "resource_id": resource_1,
            "start_time": "2026-12-01T09:00:00Z",
            "end_time": "2026-12-01T10:00:00Z",
            "notes": "Tampered notes",
        },
    ]
    for mutated_body in mutations:
        conflict = await client.post(
            "/api/v1/bookings",
            json=mutated_body,
            headers={**headers, "X-Request-Id": "req-idem-conflict"},
        )
        assert conflict.status_code == 409
        assert conflict.headers["content-type"].startswith("application/problem+json")
        problem = conflict.json()
        assert problem["status"] == 409
        assert problem["error_code"] == "IDEMPOTENCY_KEY_CONFLICT"
        assert problem["request_id"] == "req-idem-conflict"


async def test_idempotency_key_is_scoped_per_user_and_not_persisted_on_slot_overlap(
    client: AsyncClient,
    db_session: AsyncSession,
    user_factory: Callable[..., Any],
    auth_headers_factory: Callable[[User], dict[str, str]],
) -> None:
    owner = await user_factory("owner-idem-scope@example.com", role=UserRole.OWNER)
    member_1 = await user_factory("member1-idem-scope@example.com", role=UserRole.MEMBER)
    member_2 = await user_factory("member2-idem-scope@example.com", role=UserRole.MEMBER)
    resource_id = await _create_resource(client, auth_headers_factory(owner))

    shared_key = "client-generated-uuid-shared"

    resp_1 = await client.post(
        "/api/v1/bookings",
        json={
            "resource_id": resource_id,
            "start_time": "2026-12-01T11:00:00Z",
            "end_time": "2026-12-01T12:00:00Z",
        },
        headers={**auth_headers_factory(member_1), "Idempotency-Key": shared_key},
    )
    assert resp_1.status_code == 201
    assert "X-Idempotent-Replay" not in resp_1.headers

    # Different user using the exact same Idempotency-Key string gets an independent scope
    resp_2 = await client.post(
        "/api/v1/bookings",
        json={
            "resource_id": resource_id,
            "start_time": "2026-12-01T12:00:00Z",
            "end_time": "2026-12-01T13:00:00Z",
        },
        headers={**auth_headers_factory(member_2), "Idempotency-Key": shared_key},
    )
    assert resp_2.status_code == 201
    assert "X-Idempotent-Replay" not in resp_2.headers
    assert resp_2.json()["id"] != resp_1.json()["id"]
    assert resp_2.json()["user_id"] == member_2.id

    # Genuine slot overlap with a fresh Idempotency-Key returns SLOT_OVERLAP and does NOT burn key
    overlap_resp = await client.post(
        "/api/v1/bookings",
        json={
            "resource_id": resource_id,
            "start_time": "2026-12-01T11:00:00Z",
            "end_time": "2026-12-01T12:00:00Z",
        },
        headers={**auth_headers_factory(member_2), "Idempotency-Key": "unburned-key-on-409"},
    )
    assert overlap_resp.status_code == 409
    assert overlap_resp.json()["error_code"] == "SLOT_OVERLAP"

    idem_rows = (await db_session.execute(select(BookingIdempotencyKey))).scalars().all()
    assert len(idem_rows) == 2
    assert {row.idempotency_key for row in idem_rows} == {shared_key}


async def test_concurrent_20_way_identical_idempotency_key_burst_creates_single_booking(
    client: AsyncClient,
    db_session: AsyncSession,
    user_factory: Callable[..., Any],
    auth_headers_factory: Callable[[User], dict[str, str]],
) -> None:
    owner = await user_factory("owner-idem-race@example.com", role=UserRole.OWNER)
    member = await user_factory("member-idem-race@example.com", role=UserRole.MEMBER)
    resource_id = await _create_resource(client, auth_headers_factory(owner))

    headers = {
        **auth_headers_factory(member),
        "Idempotency-Key": "idem-burst-20-way",
    }
    payload = {
        "resource_id": resource_id,
        "start_time": "2026-12-01T14:00:00Z",
        "end_time": "2026-12-01T15:00:00Z",
        "notes": "20-way race",
    }

    responses = await asyncio.gather(
        *(client.post("/api/v1/bookings", json=payload, headers=headers) for _ in range(20))
    )
    assert [r.status_code for r in responses] == [201] * 20

    replay_flags = [r.headers.get("X-Idempotent-Replay") == "true" for r in responses]
    assert replay_flags.count(False) == 1
    assert replay_flags.count(True) == 19

    returned_ids = {r.json()["id"] for r in responses}
    assert len(returned_ids) == 1

    persisted_bookings = (await db_session.execute(select(Booking))).scalars().all()
    persisted_keys = (await db_session.execute(select(BookingIdempotencyKey))).scalars().all()
    assert len(persisted_bookings) == 1
    assert len(persisted_keys) == 1

    summary = (await client.get("/api/v1/metrics/summary")).json()
    assert summary["bookings"]["holds_created"] == 1
    assert summary["bookings"]["idempotent_replays"] == 19
    assert summary["bookings"]["conflicts_blocked_409"] == 0


async def test_concurrent_cross_resource_same_idempotency_key_rolls_back_savepoint(
    client: AsyncClient,
    db_session: AsyncSession,
    user_factory: Callable[..., Any],
    auth_headers_factory: Callable[[User], dict[str, str]],
) -> None:
    owner = await user_factory("owner-idem-cross@example.com", role=UserRole.OWNER)
    member = await user_factory("member-idem-cross@example.com", role=UserRole.MEMBER)
    res_a = await _create_resource(client, auth_headers_factory(owner), name="Cross Resource A")
    res_b = await _create_resource(client, auth_headers_factory(owner), name="Cross Resource B")

    headers = {**auth_headers_factory(member), "Idempotency-Key": "cross-res-key-1"}
    p_a = {
        "resource_id": res_a,
        "start_time": "2026-12-01T16:00:00Z",
        "end_time": "2026-12-01T17:00:00Z",
    }
    p_b = {
        "resource_id": res_b,
        "start_time": "2026-12-01T16:00:00Z",
        "end_time": "2026-12-01T17:00:00Z",
    }

    r_a, r_b = await asyncio.gather(
        client.post("/api/v1/bookings", json=p_a, headers=headers),
        client.post("/api/v1/bookings", json=p_b, headers=headers),
    )
    codes = sorted([r_a.status_code, r_b.status_code])
    assert codes == [201, 409]
    loser = r_a if r_a.status_code == 409 else r_b
    assert loser.json()["error_code"] == "IDEMPOTENCY_KEY_CONFLICT"

    persisted_bookings = (await db_session.execute(select(Booking))).scalars().all()
    assert len(persisted_bookings) == 1


async def test_idempotency_key_validation_and_omitted_default_behavior(
    client: AsyncClient,
    user_factory: Callable[..., Any],
    auth_headers_factory: Callable[[User], dict[str, str]],
) -> None:
    owner = await user_factory("owner-idem-val@example.com", role=UserRole.OWNER)
    member = await user_factory("member-idem-val@example.com", role=UserRole.MEMBER)
    resource_id = await _create_resource(client, auth_headers_factory(owner))
    base_headers = auth_headers_factory(member)
    payload = {
        "resource_id": resource_id,
        "start_time": "2026-12-01T18:00:00Z",
        "end_time": "2026-12-01T19:00:00Z",
    }

    blank = await client.post(
        "/api/v1/bookings",
        json=payload,
        headers={**base_headers, "Idempotency-Key": "   "},
    )
    assert blank.status_code == 422

    too_long = await client.post(
        "/api/v1/bookings",
        json=payload,
        headers={**base_headers, "Idempotency-Key": "k" * 129},
    )
    assert too_long.status_code == 422

    # Omitted Idempotency-Key preserves standard 201 -> 409 SLOT_OVERLAP behavior
    no_key_1 = await client.post("/api/v1/bookings", json=payload, headers=base_headers)
    assert no_key_1.status_code == 201
    assert "X-Idempotent-Replay" not in no_key_1.headers

    no_key_2 = await client.post("/api/v1/bookings", json=payload, headers=base_headers)
    assert no_key_2.status_code == 409
    assert no_key_2.json()["error_code"] == "SLOT_OVERLAP"


def test_alembic_upgrade_downgrade_and_reupgrade_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "alembic_roundtrip.db"
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path.as_posix()}")

    command.upgrade(alembic_cfg, "head")

    sync_engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        inspector = inspect(sync_engine)
        assert "booking_idempotency_keys" in inspector.get_table_names()

        command.downgrade(alembic_cfg, "-1")
        inspector_down = inspect(sync_engine)
        assert "booking_idempotency_keys" not in inspector_down.get_table_names()
        assert "bookings" in inspector_down.get_table_names()

        command.upgrade(alembic_cfg, "head")
        inspector_up = inspect(sync_engine)
        assert "booking_idempotency_keys" in inspector_up.get_table_names()
        uniques = {
            tuple(uq["column_names"])
            for uq in inspector_up.get_unique_constraints("booking_idempotency_keys")
        }
        assert ("user_id", "idempotency_key") in uniques
        indexes = {idx["name"] for idx in inspector_up.get_indexes("booking_idempotency_keys")}
        assert "ix_booking_idempotency_keys_user_id" in indexes
    finally:
        sync_engine.dispose()


async def test_booking_service_direct_idempotency_replay_and_conflict(
    db_session: AsyncSession,
    test_settings,
    clock,
    user_factory: Callable[..., Any],
) -> None:
    from datetime import UTC, datetime, time

    from slotguard.core.exceptions import BusinessRuleError, ConflictError
    from slotguard.core.locks import ResourceLockManager
    from slotguard.core.metrics import SlotGuardMetrics
    from slotguard.models.resource import Resource
    from slotguard.schemas.booking import BookingCreateRequest
    from slotguard.services.booking_service import BookingService

    owner = await user_factory("svc-owner@example.com", role=UserRole.OWNER)
    member = await user_factory("svc-member@example.com", role=UserRole.MEMBER)
    now = clock.now()
    resource = Resource(
        owner_id=owner.id,
        name="Direct Service Studio",
        resource_type="STUDIO",
        description="Direct service test resource",
        capacity=4,
        hourly_rate_cents=5000,
        open_time=time(8, 0),
        close_time=time(20, 0),
        slot_duration_minutes=60,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    db_session.add(resource)
    await db_session.commit()
    await db_session.refresh(resource)

    metrics = SlotGuardMetrics(clock=clock)
    service = BookingService(
        session=db_session,
        settings=test_settings,
        clock=clock,
        lock_manager=ResourceLockManager(),
        metrics=metrics,
    )
    req = BookingCreateRequest(
        resource_id=resource.id,
        start_time=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
        end_time=datetime(2026, 12, 1, 11, 0, tzinfo=UTC),
        notes="Direct call",
    )

    first = await service.create_booking(member.id, req, idempotency_key="svc-idem-01")
    assert first.idempotent_replay is False
    assert first.booking.total_price_cents == 5000

    replay = await service.create_booking(member.id, req, idempotency_key="svc-idem-01")
    assert replay.idempotent_replay is True
    assert replay.booking.id == first.booking.id
    assert metrics.snapshot().bookings_idempotent_replays == 1

    try:
        await service.create_booking(member.id, req, idempotency_key="   ")
    except BusinessRuleError:
        pass
    else:
        raise AssertionError("Expected BusinessRuleError for blank Idempotency-Key")

    mutated = BookingCreateRequest(
        resource_id=resource.id,
        start_time=datetime(2026, 12, 1, 11, 0, tzinfo=UTC),
        end_time=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        notes="Direct call",
    )
    try:
        await service.create_booking(member.id, mutated, idempotency_key="svc-idem-01")
    except ConflictError as exc:
        assert exc.error_code == "IDEMPOTENCY_KEY_CONFLICT"
    else:
        raise AssertionError("Expected ConflictError for mutated Idempotency-Key")
