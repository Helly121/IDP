"""
Tests for Issue #14: Verification dependencies, config settings,
PendingAction ORM/schema extensions, and approval_service persistence.
"""

import uuid
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.main import app
from app.core.config import Settings, settings
from app.core.database import Base, get_db, _ensure_pending_action_columns
from app.core.security import create_access_token
from app.models.user import User, UserRole
from app.models.pending_action import ActionStatus, PendingAction
from app.schemas.agent import AgentEvent, AgentEventType, PendingActionResponse
from app.services import approval_service


# ── Dependency Import Checks ──────────────────────────────────────

def test_verification_libraries_import():
    """Verify z3-solver, python-hcl2, and networkx import cleanly."""
    import z3
    import hcl2
    import networkx

    assert hasattr(z3, "Solver")
    assert hasattr(hcl2, "loads")
    assert hasattr(networkx, "DiGraph")


# ── Configuration & Fallback Resolution ───────────────────────────

def test_verification_config_defaults():
    """Verify default formal verification and blast-radius settings."""
    cfg = Settings()
    assert cfg.K8S_DIR == "/app/k8s"
    assert cfg.CEGIS_MAX_REPAIRS == 2
    assert cfg.BLAST_RADIUS_GAMMA == 0.65
    assert cfg.BLAST_RADIUS_BLOCK_THRESHOLD == 90.0


def test_k8s_dir_fallback_resolution(tmp_path, monkeypatch):
    """Verify K8S_DIR resolves configured directory or falls back to local k8s/."""
    configured_k8s = tmp_path / "custom_k8s"
    configured_k8s.mkdir()
    cfg_direct = Settings(K8S_DIR=str(configured_k8s))
    assert cfg_direct.resolve_k8s_dir() == configured_k8s.resolve()

    repo_root = tmp_path / "repo"
    k8s_dir = repo_root / "k8s"
    backend_dir = repo_root / "backend"
    k8s_dir.mkdir(parents=True)
    backend_dir.mkdir(parents=True)

    monkeypatch.chdir(backend_dir)
    cfg_fallback = Settings(K8S_DIR=str(tmp_path / "nonexistent_k8s"))
    assert cfg_fallback.resolve_k8s_dir() == k8s_dir.resolve()


# ── Schemas & SSE Events ──────────────────────────────────────────

def test_agent_event_type_includes_verification_feedback():
    """Ensure VERIFICATION_FEEDBACK is present without altering existing event names."""
    assert AgentEventType.THINKING.value == "thinking"
    assert AgentEventType.TOOL_CALL.value == "tool_call"
    assert AgentEventType.TOOL_RESULT.value == "tool_result"
    assert AgentEventType.APPROVAL_REQUIRED.value == "approval_required"
    assert AgentEventType.VERIFICATION_FEEDBACK.value == "verification_feedback"
    assert AgentEventType.FINAL_RESPONSE.value == "final_response"
    assert AgentEventType.ERROR.value == "error"

    sse = AgentEvent(
        type=AgentEventType.VERIFICATION_FEEDBACK,
        data={"sat": True, "risk_tier": "LOW"},
    ).to_sse()
    assert "event: verification_feedback\n" in sse


def test_pending_action_response_backward_compatibility():
    """PendingActionResponse serializes both legacy and verified records."""
    base_payload = {
        "id": uuid.uuid4(),
        "session_id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "tool_name": "terraform_write_file",
        "tool_params": {"file_path": "main.tf"},
        "status": "pending",
        "created_at": "2026-12-06T00:00:00Z",
    }
    legacy = PendingActionResponse(**base_payload)
    assert legacy.risk_score is None
    assert legacy.verification_report is None

    report = {
        "sat": True,
        "risk_tier": "LOW",
        "summary": "Verification successful",
        "impact_paths": [],
        "violations": [],
        "verification_ms": 0,
    }
    verified = PendingActionResponse(
        **base_payload,
        risk_score=12.5,
        verification_report=report,
    )
    assert verified.risk_score == 12.5
    assert verified.verification_report == report


# ── Database, Approval Service & Endpoint Tests ───────────────────

@pytest_asyncio.fixture
async def test_db_session():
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
    async def override_get_db():
        yield test_db_session

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_create_pending_action_with_and_without_verification_metadata(
    client: AsyncClient, test_db_session
):
    student = User(
        email="verifier@univ.edu",
        role=UserRole.STUDENT,
        hashed_password="h",
    )
    test_db_session.add(student)
    await test_db_session.flush()
    token = create_access_token(
        {"sub": str(student.id), "email": student.email, "role": "student"}
    )

    session_id = uuid.uuid4()

    # 1. Without verification metadata (existing callers)
    legacy_action = await approval_service.create_pending_action(
        db=test_db_session,
        session_id=session_id,
        user_id=student.id,
        tool_name="terraform_write_file",
        tool_params={"file_path": "main.tf", "content": "# test"},
    )
    assert legacy_action.risk_score is None
    assert legacy_action.verification_report is None

    # 2. With verification metadata
    report = {
        "sat": True,
        "risk_tier": "LOW",
        "summary": "Verification successful",
        "impact_paths": [],
        "violations": [],
        "verification_ms": 0,
    }
    verified_action = await approval_service.create_pending_action(
        db=test_db_session,
        session_id=session_id,
        user_id=student.id,
        tool_name="workflow_write",
        tool_params={"workflow_name": "ci.yml", "content": "name: CI"},
        risk_score=18.25,
        verification_report=report,
    )
    await test_db_session.commit()

    fetched = await test_db_session.get(PendingAction, verified_action.id)
    assert fetched is not None
    assert fetched.risk_score == 18.25
    assert fetched.verification_report == report

    # 3. GET /api/v1/approvals/pending exposes risk_score and verification_report
    resp = await client.get(
        "/api/v1/approvals/pending",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    items = {item["id"]: item for item in resp.json()}

    assert str(legacy_action.id) in items
    assert items[str(legacy_action.id)]["risk_score"] is None
    assert items[str(legacy_action.id)]["verification_report"] is None

    assert str(verified_action.id) in items
    assert items[str(verified_action.id)]["risk_score"] == 18.25
    assert items[str(verified_action.id)]["verification_report"] == report


@pytest.mark.asyncio
async def test_approval_service_rejects_a_formally_unsatisfiable_action(
    test_db_session,
    monkeypatch,
):
    student = User(
        email="invalid-action@univ.edu",
        role=UserRole.STUDENT,
        hashed_password="h",
    )
    guide = User(
        email="reviewer@univ.edu",
        role=UserRole.GUIDE,
        hashed_password="h",
    )
    test_db_session.add_all([student, guide])
    await test_db_session.flush()
    action = await approval_service.create_pending_action(
        db=test_db_session,
        session_id=uuid.uuid4(),
        user_id=student.id,
        tool_name="terraform_write_file",
        tool_params={"file_path": "main.tf"},
        verification_report={
            "sat": False,
            "passed": False,
            "violations": [{"details": {"rule_id": "R1_TENANT_REPLICA_QUOTA"}}],
        },
    )
    dispatched = False

    async def dispatch(*args, **kwargs):
        nonlocal dispatched
        dispatched = True

    monkeypatch.setattr(approval_service.registry, "dispatch", dispatch)

    with pytest.raises(ValueError, match="Formal policy verification failed"):
        await approval_service.approve_action(
            test_db_session,
            action.id,
            guide.id,
        )

    assert action.status == ActionStatus.PENDING
    assert dispatched is False


@pytest.mark.asyncio
async def test_approval_service_returns_only_successful_replica_escalations(
    test_db_session,
):
    student = User(
        email="quota-user@univ.edu",
        role=UserRole.STUDENT,
        hashed_password="h",
    )
    test_db_session.add(student)
    await test_db_session.flush()
    test_db_session.add_all([
        PendingAction(
            user_id=student.id,
            tool_name="policy_approve_escalation",
            tool_params={"requested_replicas": 8},
            status=ActionStatus.APPROVED,
            result={
                "success": True,
                "data": {
                    "approved": True,
                    "user_id": str(student.id),
                    "approved_replicas": 8,
                },
            },
        ),
        PendingAction(
            user_id=student.id,
            tool_name="policy_approve_escalation",
            tool_params={"requested_replicas": 20},
            status=ActionStatus.APPROVED,
            result={"success": False, "error": "execution failed"},
        ),
    ])
    await test_db_session.flush()

    approved_limit = await approval_service.get_approved_replica_escalation(
        test_db_session,
        student.id,
    )

    assert approved_limit == 8


@pytest.mark.asyncio
async def test_ensure_pending_action_columns_backfills_legacy_table():
    """Existing SQLite tables missing the new columns are upgraded in-place."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE TABLE pending_actions (
                    id CHAR(32) PRIMARY KEY,
                    session_id CHAR(32),
                    user_id CHAR(32) NOT NULL,
                    tool_name VARCHAR(100) NOT NULL,
                    tool_params JSON NOT NULL,
                    status VARCHAR(20) NOT NULL,
                    reviewed_by CHAR(32),
                    reviewed_at DATETIME,
                    rejection_reason VARCHAR(500),
                    result JSON,
                    created_at DATETIME
                )
                """
            )
        )
        await conn.run_sync(_ensure_pending_action_columns)
        # Running twice must be idempotent
        await conn.run_sync(_ensure_pending_action_columns)

        cols = await conn.run_sync(
            lambda sync_conn: {
                c["name"] for c in inspect(sync_conn).get_columns("pending_actions")
            }
        )
        assert "risk_score" in cols
        assert "verification_report" in cols

    await engine.dispose()
