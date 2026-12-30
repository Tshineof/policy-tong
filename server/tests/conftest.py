from __future__ import annotations

import asyncio
import json
import sys
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Allow importing tests.fixtures
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.fixtures.mock_corpus import seed_mock_environment  # noqa: E402

from app.api.router import reset_consult_rate_limits  # noqa: E402
from app.auth.service import reset_login_rate_limits  # noqa: E402
from app.consult.service import set_before_final_check_hook  # noqa: E402
from app.core.clock import set_clock_override  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.providers.registry import set_provider_bundle_override  # noqa: E402


@pytest.fixture(scope="session")
def event_loop_policy() -> asyncio.AbstractEventLoopPolicy:
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


@pytest_asyncio.fixture
async def db_session_factory() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    settings = get_settings()
    engine = create_async_engine(settings.test_database_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    set_clock_override(datetime(2030, 1, 10, 2, 0, 0, tzinfo=UTC))
    set_provider_bundle_override(None)
    set_before_final_check_hook(None)
    reset_consult_rate_limits()
    reset_login_rate_limits()

    try:
        yield factory
    finally:
        app.dependency_overrides.clear()
        set_clock_override(None)
        set_provider_bundle_override(None)
        set_before_final_check_hook(None)
        await engine.dispose()


@pytest_asyncio.fixture
async def db(db_session_factory: async_sessionmaker[AsyncSession]) -> AsyncGenerator[AsyncSession, None]:
    async with db_session_factory() as session:
        yield session


@pytest_asyncio.fixture
async def client(db_session_factory: async_sessionmaker[AsyncSession]) -> AsyncGenerator[AsyncClient, None]:
    _ = db_session_factory
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:5173") as ac:
        yield ac


@pytest_asyncio.fixture
async def seeded_all(
    db: AsyncSession, db_session_factory: async_sessionmaker[AsyncSession]
) -> dict[str, Any]:
    return await seed_mock_environment(db, db_session_factory, mode="published_all")


def parse_sse_frames(raw_text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):
        block = block.strip()
        if not block:
            continue
        ev_id = None
        ev_name = None
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith(":"):
                continue
            if line.startswith("id: "):
                ev_id = int(line[4:])
            elif line.startswith("event: "):
                ev_name = line[7:]
            elif line.startswith("data: "):
                data_lines.append(line[6:])
        if ev_name is not None and data_lines:
            frames.append(
                {
                    "id": ev_id,
                    "event": ev_name,
                    "data": json.loads("\n".join(data_lines)),
                }
            )
    return frames


async def post_consult(
    client: AsyncClient,
    *,
    question: str,
    region: str = "TEST_A",
    subject: str = "self",
    turn: int = 1,
    facts: dict[str, Any] | None = None,
    asked_slots: list[str] | None = None,
    reply: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> tuple[int, list[dict[str, Any]], dict[str, Any] | None]:
    rid = request_id or str(uuid.uuid4())
    payload = {
        "request_id": rid,
        "turn": turn,
        "region": region,
        "subject": subject,
        "question": question,
        "facts": facts or {},
        "asked_slots": asked_slots or [],
        "reply": reply,
    }
    resp = await client.post(
        "/api/v1/consultations/stream",
        json=payload,
        headers={"Accept": "text/event-stream"},
    )
    if resp.status_code != 200:
        return resp.status_code, [], resp.json()
    frames = parse_sse_frames(resp.text)
    result_frame = next((f["data"] for f in frames if f["event"] == "result"), None)
    return 200, frames, result_frame


async def login_admin_client(
    client: AsyncClient, login: str = "admin", password: str = "Admin123456!"
) -> str:
    resp = await client.post(
        "/api/v1/session",
        json={"login": login, "password": password},
        headers={"Origin": "http://127.0.0.1:5173"},
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrf_token"])
