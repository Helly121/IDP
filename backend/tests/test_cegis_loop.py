"""
Tests for Issue #19: Unified Verification Service & Bounded CEGIS Self-Repair Loop.
Uses offline scripted fake Gemini models and an isolated temporary SQLite database.
"""

import json
import shutil
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from google.generativeai import protos
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.core.config import settings
from app.core.database import Base
from app.mcp_servers.base import ToolResult
from app.mcp_servers.registry import registry
from app.models.deployment import DatabaseType, Deployment, DeploymentStatus
from app.models.pending_action import PendingAction
from app.models.project import Project
from app.models.user import User, UserRole
from app.services import ai_service, staging_service
from app.verification.verifier_service import VerificationBundle, verify_staged_proposal


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _fc_response(name: str, args: dict) -> protos.GenerateContentResponse:
    return protos.GenerateContentResponse(
        candidates=[
            protos.Candidate(
                content=protos.Content(
                    parts=[
                        protos.Part(
                            function_call=protos.FunctionCall(name=name, args=args)
                        )
                    ]
                )
            )
        ],
        usage_metadata=protos.GenerateContentResponse.UsageMetadata(
            prompt_token_count=50, candidates_token_count=20, total_token_count=70
        ),
    )


def _text_response(text: str) -> protos.GenerateContentResponse:
    return protos.GenerateContentResponse(
        candidates=[
            protos.Candidate(
                content=protos.Content(parts=[protos.Part(text=text)])
            )
        ],
        usage_metadata=protos.GenerateContentResponse.UsageMetadata(
            prompt_token_count=50, candidates_token_count=10, total_token_count=60
        ),
    )


def _parse_sse(sse_list: list[str]) -> list[dict]:
    events = []
    for chunk in sse_list:
        for line in chunk.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


@pytest_asyncio.fixture
async def isolated_env(tmp_path, monkeypatch):
    """Set up isolated SQLite DB + temp staging root + repo paths."""
    db_path = tmp_path / "cegis_test.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)

    root = _repo_root()
    monkeypatch.setattr(settings, "STAGING_ROOT", str(staging_dir))
    monkeypatch.setattr(settings, "IAC_DIR", str(root / "iac"))
    monkeypatch.setattr(settings, "WORKFLOWS_DIR", str(root / ".github" / "workflows"))
    monkeypatch.setattr(settings, "K8S_DIR", str(root / "k8s"))
    monkeypatch.setattr(ai_service, "async_session_factory", session_factory)

    registry.initialize()

    yield session_factory, staging_dir

    shutil.rmtree(staging_dir, ignore_errors=True)
    await engine.dispose()


async def _create_student_user(session_factory, existing_replicas: int = 0) -> User:
    async with session_factory() as db:
        user = User(
            email=f"student_{uuid.uuid4().hex[:6]}@univ.edu",
            role=UserRole.STUDENT,
            full_name="Test Student",
            hashed_password="h",
        )
        db.add(user)
        await db.flush()
        if existing_replicas > 0:
            proj = Project(
                service_name="existing-app",
                owner_id=user.id,
                language="python",
            )
            db.add(proj)
            await db.flush()
            dep = Deployment(
                project_id=proj.id,
                replicas=existing_replicas,
                db_type=DatabaseType.NONE,
                status=DeploymentStatus.RUNNING,
                namespace="idp-student-demo",
            )
            db.add(dep)
        await db.commit()
        return user


def _k8s_manifest(name: str, replicas: int, namespace: str = "idp-student-demo", with_limits: bool = True) -> str:
    limits_block = (
        "          resources:\n"
        "            limits:\n"
        "              cpu: '500m'\n"
        "              memory: '256Mi'\n"
        if with_limits
        else ""
    )
    return (
        "apiVersion: apps/v1\n"
        "kind: Deployment\n"
        "metadata:\n"
        f"  name: {name}\n"
        f"  namespace: {namespace}\n"
        "spec:\n"
        f"  replicas: {replicas}\n"
        "  template:\n"
        "    spec:\n"
        "      containers:\n"
        f"        - name: {name}\n"
        f"          image: ghcr.io/academic-idp/{name}:latest\n"
        "          ports:\n"
        "            - containerPort: 8000\n"
        f"{limits_block}"
    )


# ── A. Unified Verification Service Tests ─────────────────────────

@pytest.mark.asyncio
async def test_verify_staged_proposal_returns_complete_bundle(isolated_env):
    session_factory, _ = isolated_env
    user = await _create_student_user(session_factory, existing_replicas=1)
    sid = uuid.uuid4()
    root = _repo_root()

    staging_service.stage_terraform_patch(
        session_id=sid,
        file_path="environments/dev/main.tf",
        old_string='max_pods     = "10"',
        new_string='max_pods     = "12"',
        real_iac_root=root / "iac",
    )

    async with session_factory() as db:
        bundle = await verify_staged_proposal(
            db=db,
            session_id=sid,
            user_id=user.id,
            tool_name="terraform_patch_file",
            tool_params={"file_path": "environments/dev/main.tf"},
        )

    assert isinstance(bundle, VerificationBundle)
    assert bundle.sat is True
    assert bundle.verification_ms >= 0
    assert bundle.risk_score >= 0
    assert bundle.verification_report["sat"] is True
    assert bundle.verification_report["verification_ms"] == bundle.verification_ms
    assert "tf_module:environments/dev:student_demo" in bundle.delta.modified_nodes


# ── B. Successful Verification & Persistence Tests ────────────────

@pytest.mark.asyncio
async def test_cegis_valid_proposal_creates_pending_action_with_metadata(isolated_env):
    session_factory, _ = isolated_env
    user = await _create_student_user(session_factory)
    sid = uuid.uuid4()

    valid_yaml = _k8s_manifest("student-api", replicas=2)

    class ScriptedChat:
        def __init__(self):
            self.turn = 0
            self.received = []

        async def send_message_async(self, content):
            self.turn += 1
            self.received.append(content)
            if self.turn == 1:
                return _fc_response(
                    "k8s_apply_manifest",
                    {"namespace": "idp-student-demo", "manifest_yaml": valid_yaml},
                )
            return _text_response("Queued for approval.")

    class FakeModel:
        def start_chat(self, history=None):
            return ScriptedChat()

    sse_raw = [
        sse
        async for sse in ai_service.run_agent_stream(
            "Deploy student-api with 2 replicas",
            str(user.id),
            session_id=str(sid),
            model=FakeModel(),
        )
    ]
    events = _parse_sse(sse_raw)

    vf_events = [e for e in events if e["type"] == "verification_feedback"]
    assert len(vf_events) == 1
    assert vf_events[0]["data"]["sat"] is True
    assert vf_events[0]["data"]["risk_tier"] in ("LOW", "MEDIUM", "HIGH", "CRITICAL")

    ar_events = [e for e in events if e["type"] == "approval_required"]
    assert len(ar_events) == 1
    assert ar_events[0]["data"]["sat"] is True
    assert "risk_score" in ar_events[0]["data"]
    assert "risk_tier" in ar_events[0]["data"]

    async with session_factory() as db:
        actions = list((await db.execute(select(PendingAction))).scalars().all())
        assert len(actions) == 1
        assert actions[0].risk_score == ar_events[0]["data"]["risk_score"]
        assert actions[0].verification_report is not None
        assert actions[0].verification_report["sat"] is True


# ── C. Failed Verification & Auto-Repair Loop Tests ───────────────

@pytest.mark.asyncio
async def test_cegis_repairs_unsat_proposal_on_turn_2(isolated_env):
    session_factory, _ = isolated_env
    user = await _create_student_user(session_factory)
    sid = uuid.uuid4()

    invalid_yaml = _k8s_manifest("student-api", replicas=5)  # Exceeds student limit 3
    repaired_yaml = _k8s_manifest("student-api", replicas=2)

    chat_holder = {}

    class RepairingChat:
        def __init__(self):
            self.turn = 0
            self.feedback_payloads = []

        async def send_message_async(self, content):
            self.turn += 1
            if self.turn == 1:
                return _fc_response(
                    "k8s_apply_manifest",
                    {"namespace": "idp-student-demo", "manifest_yaml": invalid_yaml},
                )
            if self.turn == 2:
                # Capture structured Z3 feedback sent to Gemini
                self.feedback_payloads.append(content)
                return _fc_response(
                    "k8s_apply_manifest",
                    {"namespace": "idp-student-demo", "manifest_yaml": repaired_yaml},
                )
            return _text_response("Repaired and queued for approval.")

    class FakeModel:
        def start_chat(self, history=None):
            c = RepairingChat()
            chat_holder["chat"] = c
            return c

    sse_raw = [
        sse
        async for sse in ai_service.run_agent_stream(
            "Deploy student-api",
            str(user.id),
            session_id=str(sid),
            model=FakeModel(),
        )
    ]
    events = _parse_sse(sse_raw)

    vf_events = [e for e in events if e["type"] == "verification_feedback"]
    assert len(vf_events) == 2
    assert vf_events[0]["data"]["sat"] is False
    assert vf_events[0]["data"]["attempt"] == 1
    assert vf_events[0]["data"]["max_attempts"] == settings.CEGIS_MAX_REPAIRS
    assert len(vf_events[0]["data"]["violations"]) >= 1
    assert vf_events[1]["data"]["sat"] is True

    # Verify structured feedback passed to Gemini
    fb_parts = chat_holder["chat"].feedback_payloads[0]
    fb_resp = dict(fb_parts[0].function_response.response)
    assert fb_resp["status"] == "verification_failed"
    assert fb_resp["attempt"] == 1
    assert len(fb_resp["counterexamples"]) >= 1
    assert len(fb_resp["repair_targets"]) >= 1

    ar_events = [e for e in events if e["type"] == "approval_required"]
    assert len(ar_events) == 1

    async with session_factory() as db:
        actions = list((await db.execute(select(PendingAction))).scalars().all())
        assert len(actions) == 1
        assert "replicas: 2" in actions[0].tool_params["manifest_yaml"]


@pytest.mark.asyncio
async def test_high_risk_sat_proposal_blocked_before_hitl(isolated_env, monkeypatch):
    session_factory, _ = isolated_env
    user = await _create_student_user(session_factory)
    sid = uuid.uuid4()
    monkeypatch.setattr(settings, "BLAST_RADIUS_BLOCK_THRESHOLD", 5.0)
    monkeypatch.setattr(settings, "CEGIS_MAX_REPAIRS", 0)

    valid_yaml = _k8s_manifest("student-api", replicas=2)

    class HighRiskChat:
        def __init__(self):
            self.turn = 0

        async def send_message_async(self, content):
            self.turn += 1
            if self.turn == 1:
                return _fc_response(
                    "k8s_apply_manifest",
                    {"namespace": "idp-student-demo", "manifest_yaml": valid_yaml},
                )
            return _text_response("Blocked due to blast-radius risk.")

    class FakeModel:
        def start_chat(self, history=None):
            return HighRiskChat()

    events = _parse_sse(
        [
            sse
            async for sse in ai_service.run_agent_stream(
                "Deploy high risk",
                str(user.id),
                session_id=str(sid),
                model=FakeModel(),
            )
        ]
    )

    assert len([e for e in events if e["type"] == "approval_required"]) == 0
    assert len([e for e in events if e["type"] == "verification_feedback"]) == 1
    async with session_factory() as db:
        actions = list((await db.execute(select(PendingAction))).scalars().all())
        assert len(actions) == 0


# ── D. Attempt Exhaustion & Exception Cleanup Tests ───────────────

@pytest.mark.asyncio
async def test_cegis_exhaustion_cleans_staging_and_creates_zero_pending_actions(isolated_env):
    session_factory, _ = isolated_env
    user = await _create_student_user(session_factory)
    sid = uuid.uuid4()

    # 3 distinct invalid proposals (> CEGIS_MAX_REPAIRS = 2)
    class AlwaysInvalidChat:
        def __init__(self):
            self.turn = 0
            self.last_response = None

        async def send_message_async(self, content):
            self.turn += 1
            if self.turn <= 3:
                bad_yaml = _k8s_manifest(f"bad-app-{self.turn}", replicas=5 + self.turn)
                return _fc_response(
                    "k8s_apply_manifest",
                    {"namespace": "idp-student-demo", "manifest_yaml": bad_yaml},
                )
            self.last_response = content
            return _text_response("Rejected after retries exhausted.")

    holder = {}

    class FakeModel:
        def start_chat(self, history=None):
            c = AlwaysInvalidChat()
            holder["chat"] = c
            return c

    events = _parse_sse(
        [
            sse
            async for sse in ai_service.run_agent_stream(
                "Deploy invalid app",
                str(user.id),
                session_id=str(sid),
                model=FakeModel(),
            )
        ]
    )

    vf_events = [e for e in events if e["type"] == "verification_feedback"]
    assert [e["data"]["attempt"] for e in vf_events] == [1, 2, 3]
    assert len([e for e in events if e["type"] == "approval_required"]) == 0

    rej = dict(holder["chat"].last_response[0].function_response.response)
    assert rej["status"] == "verification_rejected"
    assert staging_service.has_staged_files(sid) is False

    async with session_factory() as db:
        actions = list((await db.execute(select(PendingAction))).scalars().all())
        assert len(actions) == 0


@pytest.mark.asyncio
async def test_verification_exception_cleans_staging_safely(isolated_env):
    session_factory, _ = isolated_env
    user = await _create_student_user(session_factory)
    sid = uuid.uuid4()

    valid_yaml = _k8s_manifest("student-api", replicas=2)

    class OneShotChat:
        def __init__(self):
            self.turn = 0

        async def send_message_async(self, content):
            self.turn += 1
            if self.turn == 1:
                return _fc_response(
                    "k8s_apply_manifest",
                    {"namespace": "idp-student-demo", "manifest_yaml": valid_yaml},
                )
            return _text_response("Handled error.")

    class FakeModel:
        def start_chat(self, history=None):
            return OneShotChat()

    with patch(
        "app.verification.verifier_service.verify_staged_proposal",
        side_effect=RuntimeError("boom"),
    ):
        events = _parse_sse(
            [
                sse
                async for sse in ai_service.run_agent_stream(
                    "Deploy",
                    str(user.id),
                    session_id=str(sid),
                    model=FakeModel(),
                )
            ]
        )

    assert staging_service.has_staged_files(sid) is False
    assert len([e for e in events if e["type"] == "approval_required"]) == 0
    tool_errs = [e for e in events if e["type"] == "tool_result" and not e["data"]["success"]]
    assert len(tool_errs) == 1
    assert "boom" in tool_errs[0]["data"]["error"]


# ── E. Read-Only Single Dispatch Regression Test ──────────────────

@pytest.mark.asyncio
async def test_read_only_tool_dispatched_exactly_once(isolated_env):
    session_factory, _ = isolated_env
    user = await _create_student_user(session_factory)

    class ReadOnlyChat:
        def __init__(self):
            self.turn = 0

        async def send_message_async(self, content):
            self.turn += 1
            if self.turn == 1:
                return _fc_response(
                    "policy_estimate_cost",
                    {"replicas": 2, "db_type": "none"},
                )
            return _text_response("Estimated cost.")

    class FakeModel:
        def start_chat(self, history=None):
            return ReadOnlyChat()

    mock_dispatch = AsyncMock(
        return_value=ToolResult(success=True, data={"total_monthly_cost_usd": 5.0})
    )
    with patch.object(ai_service.registry, "dispatch", mock_dispatch):
        events = _parse_sse(
            [
                sse
                async for sse in ai_service.run_agent_stream(
                    "Estimate cost for 2 replicas",
                    str(user.id),
                    model=FakeModel(),
                )
            ]
        )

    assert mock_dispatch.await_count == 1
    assert any(e["type"] == "final_response" for e in events)
