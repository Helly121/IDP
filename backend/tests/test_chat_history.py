"""
Tests for per-service retained AI chat history, cross-service isolation,
RBAC authorization, cascade deletion, and compact conversation context.
"""

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.main import app
from app.models.project import Project
from app.models.user import User, UserRole
from app.services import chat_history_service, project_service


@pytest_asyncio.fixture
async def test_db_session():
    """Create a fresh in-memory SQLite database for each test function."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as session:
        yield session

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture
async def client(test_db_session):
    """FastAPI AsyncClient wired to the test database session."""
    async def override_get_db():
        yield test_db_session

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_service_chats_are_retained_and_isolated_per_service(client: AsyncClient, test_db_session):
    student = User(email="svc-owner@univ.edu", role=UserRole.STUDENT, hashed_password="h")
    other_student = User(email="other@univ.edu", role=UserRole.STUDENT, hashed_password="h")
    test_db_session.add_all([student, other_student])
    await test_db_session.flush()

    svc_a = Project(service_name="billing-api", owner_id=student.id, language="python", framework="fastapi")
    svc_b = Project(service_name="orders-api", owner_id=student.id, language="go", framework="gin")
    test_db_session.add_all([svc_a, svc_b])
    await test_db_session.flush()

    await chat_history_service.append_message(
        test_db_session,
        user_id=student.id,
        project_id=svc_a.id,
        role="user",
        content="Deploy billing-api workflow",
    )
    await chat_history_service.append_message(
        test_db_session,
        user_id=student.id,
        project_id=svc_a.id,
        role="agent",
        content="Queued billing-api workflow",
        events=[{"type": "final_response", "data": {"message": "Queued billing-api workflow"}}],
    )
    await chat_history_service.append_message(
        test_db_session,
        user_id=student.id,
        project_id=svc_b.id,
        role="user",
        content="Check orders-api replicas",
    )
    await chat_history_service.append_message(
        test_db_session,
        user_id=student.id,
        project_id=None,
        role="user",
        content="General platform question",
    )
    await test_db_session.commit()

    token = create_access_token({"sub": str(student.id), "email": student.email, "role": "student"})
    other_token = create_access_token({"sub": str(other_student.id), "email": other_student.email, "role": "student"})

    # Service A returns only Service A's retained turns
    res_a = await client.get(
        f"/api/v1/agent/history?project_id={svc_a.id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res_a.status_code == 200
    data_a = res_a.json()
    assert [m["content"] for m in data_a] == ["Deploy billing-api workflow", "Queued billing-api workflow"]

    # Service B returns only Service B's retained turns
    res_b = await client.get(
        f"/api/v1/agent/history?project_id={svc_b.id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res_b.status_code == 200
    assert [m["content"] for m in res_b.json()] == ["Check orders-api replicas"]

    # General workspace (no project_id) stays completely separate
    res_gen = await client.get(
        "/api/v1/agent/history",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res_gen.status_code == 200
    assert [m["content"] for m in res_gen.json()] == ["General platform question"]

    # Another student cannot view Service A's chat history
    res_forbidden = await client.get(
        f"/api/v1/agent/history?project_id={svc_a.id}",
        headers={"Authorization": f"Bearer {other_token}"},
    )
    assert res_forbidden.status_code == 403

    # Clearing Service A chat leaves Service B intact
    res_clear = await client.delete(
        f"/api/v1/agent/history?project_id={svc_a.id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res_clear.status_code == 200
    assert res_clear.json()["deleted"] == 2

    res_a_after = await client.get(
        f"/api/v1/agent/history?project_id={svc_a.id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res_a_after.json() == []

    res_b_after = await client.get(
        f"/api/v1/agent/history?project_id={svc_b.id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert len(res_b_after.json()) == 1

    # Deleting Service B cascades to its retained chat
    await project_service.delete_project(test_db_session, svc_b)
    await test_db_session.commit()
    remaining_b = await chat_history_service.list_messages(test_db_session, student.id, svc_b.id)
    assert remaining_b == []


@pytest.mark.asyncio
async def test_compact_conversation_history_summarizes_recent_turns(test_db_session):
    user = User(email="ctx@univ.edu", role=UserRole.STUDENT, hashed_password="h")
    test_db_session.add(user)
    await test_db_session.flush()

    m1 = await chat_history_service.append_message(
        test_db_session,
        user_id=user.id,
        project_id=None,
        role="user",
        content="Add CI workflow for auth-service",
    )
    m2 = await chat_history_service.append_message(
        test_db_session,
        user_id=user.id,
        project_id=None,
        role="agent",
        content="Queued approval",
        events=[{"type": "approval_required", "data": {"tool_name": "workflow_write", "action_id": "abc"}}],
    )
    block = chat_history_service.build_compact_conversation_history([m1, m2])
    assert "[Previous Conversation For This Service]" in block
    assert "User: Add CI workflow for auth-service" in block
    assert "Queued workflow_write for approval" in block
