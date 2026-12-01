from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from alembic import command
from alembic.config import Config
import psycopg
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient, Limits, Response
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import app.cache as cache
import app.db as db
from app.main import app
from app.config import get_settings

DEFAULT_TEST_DATABASE_URL = (
    "postgresql+asyncpg://booking:booking@localhost:25432/booking_test"
)
DEFAULT_TEST_REDIS_URL = "redis://localhost:26379/15"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _test_database_url() -> str:
    return os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)


def _to_psycopg_url(async_url: str) -> str:
    return async_url.replace("postgresql+asyncpg://", "postgresql://", 1)


def _admin_url(async_url: str) -> str:
    parsed = urlparse(_to_psycopg_url(async_url))
    return urlunparse(parsed._replace(path="/postgres"))


def _db_name(async_url: str) -> str:
    return urlparse(_to_psycopg_url(async_url)).path.lstrip("/")


def _ensure_database(async_url: str) -> None:
    name = _db_name(async_url)
    with psycopg.connect(_admin_url(async_url), autocommit=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (name,)
        ).fetchone()
        if not exists:
            conn.execute(f'CREATE DATABASE "{name}"')


def _run_migrations(async_url: str) -> None:
    os.environ["DATABASE_URL"] = async_url
    get_settings.cache_clear()

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", async_url)
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session")
def test_database_url() -> str:
    url = _test_database_url()
    _ensure_database(url)
    _run_migrations(url)
    return url


def _test_redis_url() -> str:
    return os.environ.get("TEST_REDIS_URL", DEFAULT_TEST_REDIS_URL)


@pytest_asyncio.fixture
async def patch_app_db(test_database_url: str) -> AsyncIterator[None]:
    os.environ["DATABASE_URL"] = test_database_url
    os.environ["REDIS_URL"] = _test_redis_url()
    # Не цеплять pydevd из .env во время pytest
    os.environ["DEBUG"] = "false"
    get_settings.cache_clear()

    engine = create_async_engine(
        test_database_url,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=10,
    )
    session_local = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    db.engine = engine
    db.SessionLocal = session_local

    redis_client = Redis.from_url(
        _test_redis_url(),
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=1.0,
        socket_timeout=1.0,
    )
    try:
        await redis_client.ping()
    except Exception as exc:  # noqa: BLE001
        await redis_client.aclose()
        pytest.skip(f"Redis unavailable for tests: {exc}")

    await redis_client.flushdb()
    cache.set_redis(redis_client)

    async with engine.begin() as conn:
        await conn.execute(
            text("TRUNCATE bookings, events, users RESTART IDENTITY CASCADE")
        )
        await conn.execute(text("INSERT INTO events (capacity) VALUES (10)"))
        await conn.execute(
            text("INSERT INTO users (id) SELECT n FROM generate_series(1, 100) AS n")
        )

    try:
        yield
    finally:
        await redis_client.flushdb()
        await redis_client.aclose()
        cache.set_redis(None)
        await engine.dispose()


@pytest_asyncio.fixture
async def client(patch_app_db: None) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@dataclass(frozen=True)
class DualApi:
    """Два независимых uvicorn-процесса с общей PostgreSQL."""

    a: AsyncClient
    b: AsyncClient
    session_maker: async_sessionmaker[AsyncSession]


def _free_ports(count: int) -> list[int]:
    sockets: list[socket.socket] = []
    try:
        ports: list[int] = []
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            ports.append(int(sock.getsockname()[1]))
            sockets.append(sock)
        return ports
    finally:
        for sock in sockets:
            sock.close()


def _start_api_process(
    *, port: int, database_url: str, redis_url: str
) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    env["REDIS_URL"] = redis_url
    env["DEBUG"] = "false"
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=PROJECT_ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


async def _wait_api_ready(base_url: str, proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 15.0
    async with AsyncClient(base_url=base_url, timeout=1.0) as probe:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(
                    f"API process exited early with code {proc.returncode}"
                )
            try:
                response = await probe.get("/events")
                if response.status_code == 200:
                    return
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.05)
    raise RuntimeError(f"API at {base_url} did not become ready")


def _stop_api_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@pytest_asyncio.fixture
async def dual_api(test_database_url: str) -> AsyncIterator[DualApi]:
    """Два процесса API + общая тестовая PostgreSQL (и общий Redis)."""
    redis_url = _test_redis_url()
    os.environ["DEBUG"] = "false"
    get_settings.cache_clear()

    engine = create_async_engine(
        test_database_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
    )
    session_maker = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    redis_client = Redis.from_url(
        redis_url,
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=1.0,
        socket_timeout=1.0,
    )
    try:
        await redis_client.ping()
    except Exception as exc:  # noqa: BLE001
        await redis_client.aclose()
        await engine.dispose()
        pytest.skip(f"Redis unavailable for tests: {exc}")

    await redis_client.flushdb()
    async with engine.begin() as conn:
        await conn.execute(
            text("TRUNCATE bookings, events, users RESTART IDENTITY CASCADE")
        )
        await conn.execute(text("INSERT INTO events (capacity) VALUES (10)"))
        await conn.execute(
            text("INSERT INTO users (id) SELECT n FROM generate_series(1, 100) AS n")
        )

    port_a, port_b = _free_ports(2)
    proc_a = _start_api_process(
        port=port_a, database_url=test_database_url, redis_url=redis_url
    )
    proc_b = _start_api_process(
        port=port_b, database_url=test_database_url, redis_url=redis_url
    )
    base_a = f"http://127.0.0.1:{port_a}"
    base_b = f"http://127.0.0.1:{port_b}"
    limits = Limits(max_connections=120, max_keepalive_connections=60)

    try:
        await _wait_api_ready(base_a, proc_a)
        await _wait_api_ready(base_b, proc_b)
        async with (
            AsyncClient(base_url=base_a, timeout=60.0, limits=limits) as client_a,
            AsyncClient(base_url=base_b, timeout=60.0, limits=limits) as client_b,
        ):
            yield DualApi(a=client_a, b=client_b, session_maker=session_maker)
    finally:
        _stop_api_process(proc_a)
        _stop_api_process(proc_b)
        await redis_client.flushdb()
        await redis_client.aclose()
        await engine.dispose()


@pytest_asyncio.fixture
async def redis_client(patch_app_db: None) -> Redis:
    client = cache.get_redis()
    assert client is not None
    return client


@pytest_asyncio.fixture
async def session(patch_app_db: None) -> AsyncIterator[AsyncSession]:
    async with db.SessionLocal() as s:
        yield s


@pytest.fixture
def event_id() -> int:
    return 1


def auth_headers(user_id: int, idempotency_key: int | None = None) -> dict[str, str]:
    headers = {"X-User-Id": str(user_id)}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = str(idempotency_key)
    return headers


async def create_booking(
    client: AsyncClient,
    *,
    user_id: int,
    event_id: int,
    count: int = 1,
    idempotency_key: int,
) -> Response:
    return await client.post(
        "/bookings",
        json={"event_id": event_id, "count": count},
        headers=auth_headers(user_id, idempotency_key),
    )


async def set_booking_created_at(
    session: AsyncSession, booking_id: int, created_at: datetime
) -> None:
    await session.execute(
        text("UPDATE bookings SET created_at = :ts WHERE id = :id"),
        {"ts": created_at, "id": booking_id},
    )
    await session.commit()
