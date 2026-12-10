"""CEGIS orchestrator and unified-verifier coverage."""

import json
import uuid
from dataclasses import dataclass, field

import pytest
import pytest_asyncio
from google.generativeai import protos
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import Base, init_db
from app.models.deployment import Deployment, DatabaseType, DeploymentStatus
from app.models.project import Project
from app.models.user import User, UserRole
from app.models.pending_action import PendingAction
from app.services import staging_service
from app.services.ai_service import run_agent_stream
from app.verification import verifier_service


@dataclass
class FakeWitness:
    def to_dict(self):
        return {
            "description": "replicas exceed tenant quota",
            "details": {"rule_id": "R1_TENANT_REPLICA_QUOTA", "repair_hint": "Reduce replicas"},
        }


@dataclass
class FakeVerificationBundle:
    sat: bool = True
    risk_score: float = 12.0
    risk_tier: str = "LOW"
    offending_files: list[str] = field(default_factory=list)
    offending_nodes: list[str] = field(default_factory=list)
    violations: list[object] = field(default_factory=list)

    def to_dict(self):
        return {
            "sat": self.sat,
            "passed": self.sat,
            "risk_score": self.risk_score,
            "risk_tier": self.risk_tier,
            "offending_files": self.offending_files,
            "offending_nodes": self.offending_nodes,
            "violations": [v.to_dict() for v in self.violations],
            "verification_ms": 1.25,
            "duration_ms": 2.5,
        }


@pytest_asyncio.fixture(autouse=True)
async def setup_cegis_db():
    await init_db()


@pytest_asyncio.fixture
async def verifier_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with factory() as db:
        yield db
    await engine.dispose()


@pytest.mark.asyncio
async def test_unified_verifier_builds_graphs_and_persists_real_metadata(verifier_db, tmp_path, monkeypatch):
    iac = tmp_path / "iac"
    wf = tmp_path / ".github" / "workflows"
    k8s = tmp_path / "k8s"
    staged_iac = tmp_path / "staged" / "iac"
    iac.mkdir(parents=True)
    wf.mkdir(parents=True)
    k8s.mkdir(parents=True)
    staged_iac.mkdir(parents=True)
    (iac / "main.tf").write_text('variable "name" { default = "demo" }\n')
    (wf / "ci.yml").write_text("name: CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n")
    (k8s / "deployment.yaml").write_text("apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: demo\nspec:\n  replicas: 1\n")
    (staged_iac / "main.tf").write_text('variable "name" { default = "demo" }\nvariable "replicas" { default = 3 }\n')

    user = User(email="cegis@example.edu", role=UserRole.STUDENT, hashed_password="x")
    verifier_db.add(user)
    await verifier_db.flush()
    project = Project(service_name="demo", owner_id=user.id, language="python")
    verifier_db.add(project)
    await verifier_db.flush()
    deployment = Deployment(project_id=project.id, replicas=1, db_type=DatabaseType.NONE, status=DeploymentStatus.RUNNING)
    verifier_db.add(deployment)
    await verifier_db.commit()

    monkeypatch.setattr(
        staging_service,
        "resolve_effective_roots",
        lambda sid, proposal_id=None: {
            "baseline": {"iac_root": iac, "workflows_root": wf, "k8s_root": k8s},
            "staged": {"iac_root": staged_iac, "workflows_root": wf, "k8s_root": k8s},
        },
    )

    bundle = await verifier_service.verify_proposal(
        db=verifier_db,
        agent_session_id=uuid.uuid4(),
        authenticated_user_id=user.id,
        proposed_tool_name="terraform_write_file",
        proposed_tool_params={"file_path": "main.tf", "content": "# staged"},
        project_id=project.id,
    )

    report = bundle.to_dict()
    assert isinstance(report["sat"], bool)
    assert report["risk_tier"] in {"LOW", "MEDIUM", "HIGH", "CRITICAL"}
    assert 0 <= report["risk_score"] <= 100
    assert report["duration_ms"] >= 0
    assert report["project_metadata"]
    assert report["deployment_metadata"]
    assert set(report["baseline_roots"]) == {"iac_root", "workflows_root", "k8s_root"}
    assert report["added_nodes"] or report["modified_nodes"] or report["removed_nodes"]


class FakeChat:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.turn = 0
        self.history = []

    async def send_message_async(self, content):
        self.turn += 1
        response = next(self.responses)
        if callable(response):
            response = response(content)
        return response


class FakeModel:
    def __init__(self, chat):
        self.chat = chat

    def start_chat(self, history=None):
        return self.chat


def function_response(name, args):
    return protos.GenerateContentResponse(
        candidates=[protos.Candidate(content=protos.Content(parts=[protos.Part(
            function_call=protos.FunctionCall(name=name, args=args)
        )]))]
    )


def text_response(text):
    return protos.GenerateContentResponse(
        candidates=[protos.Candidate(content=protos.Content(parts=[protos.Part(text=text)]))]
    )


@pytest.mark.asyncio
async def test_successful_cegis_proposal_creates_one_verified_action(monkeypatch, tmp_path):
    user_id = uuid.uuid4()
    bundle = FakeVerificationBundle(sat=True, risk_score=18.0, risk_tier="LOW")

    async def fake_verify(*args, **kwargs):
        return bundle

    monkeypatch.setattr("app.verification.verifier_service.verify_proposal", fake_verify)
    monkeypatch.setattr(staging_service, "stage_terraform_file", lambda **kwargs: tmp_path / "main.tf")
    monkeypatch.setattr("app.core.database.async_session_factory", __import__("app.core.database", fromlist=["async_session_factory"]).async_session_factory)

    from app.core.database import async_session_factory
    async with async_session_factory() as db:
        db.add(User(id=user_id, email=f"success_{user_id.hex[:6]}@test.local", role=UserRole.STUDENT, hashed_password="x"))
        await db.commit()

    chat = FakeChat([
        function_response("terraform_write_file", {"file_path": "main.tf", "content": "# ok"}),
        text_response("Queued for approval."),
    ])
    events = []
    async for sse in run_agent_stream("write main", str(user_id), model=FakeModel(chat)):
        for line in sse.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))

    approval = [e for e in events if e["type"] == "approval_required"]
    feedback = [e for e in events if e["type"] == "verification_feedback"]
    assert len(approval) == 1
    assert approval[0]["data"]["risk_score"] == 18.0
    assert approval[0]["data"]["sat"] is True
    assert feedback

    async with async_session_factory() as db:
        from sqlalchemy import select
        actions = list((await db.execute(select(PendingAction).where(PendingAction.user_id == user_id))).scalars())
        assert len(actions) == 1
        assert actions[0].risk_score == 18.0
        assert actions[0].verification_report["sat"] is True


@pytest.mark.asyncio
async def test_unsat_feedback_triggers_repaired_proposal(monkeypatch, tmp_path):
    user_id = uuid.uuid4()
    bad = FakeVerificationBundle(
        sat=False,
        risk_score=95.0,
        risk_tier="CRITICAL",
        offending_files=["k8s/deployment.yaml"],
        offending_nodes=["k8s-workload:demo"],
        violations=[FakeWitness()],
    )
    good = FakeVerificationBundle(sat=True, risk_score=10.0, risk_tier="LOW")
    calls = iter([bad, good])
    verified_proposal_ids = []

    async def fake_verify(*args, **kwargs):
        verified_proposal_ids.append(str(kwargs["proposal_id"]))
        return next(calls)

    monkeypatch.setattr("app.verification.verifier_service.verify_proposal", fake_verify)
    monkeypatch.setattr(staging_service, "stage_terraform_file", lambda **kwargs: tmp_path / "main.tf")

    from app.core.database import async_session_factory
    async with async_session_factory() as db:
        db.add(User(id=user_id, email=f"repair_{user_id.hex[:6]}@test.local", role=UserRole.STUDENT, hashed_password="x"))
        await db.commit()

    chat = FakeChat([
        function_response("terraform_write_file", {"file_path": "main.tf", "content": "# bad"}),
        function_response("terraform_write_file", {"file_path": "main.tf", "content": "# fixed"}),
        text_response("Corrected and queued."),
    ])
    events = []
    async for sse in run_agent_stream("repair main", str(user_id), model=FakeModel(chat)):
        for line in sse.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))

    feedback = [e for e in events if e["type"] == "verification_feedback"]
    approvals = [e for e in events if e["type"] == "approval_required"]
    assert len(feedback) == 2  # failed feedback plus successful verification feedback
    assert len(approvals) == 1
    assert len(verified_proposal_ids) == 2
    assert verified_proposal_ids[0] == verified_proposal_ids[1]


@pytest.mark.asyncio
async def test_retry_exhaustion_cleans_staging_without_pending_action(monkeypatch, tmp_path):
    user_id = uuid.uuid4()
    bad = FakeVerificationBundle(sat=False, risk_score=99.0, risk_tier="CRITICAL", violations=[FakeWitness()])

    async def fake_verify(*args, **kwargs):
        return bad

    monkeypatch.setattr("app.verification.verifier_service.verify_proposal", fake_verify)
    monkeypatch.setattr(staging_service, "stage_terraform_file", lambda **kwargs: tmp_path / "main.tf")
    monkeypatch.setattr(staging_service, "cleanup_staging", lambda sid: None)
    monkeypatch.setattr(staging_service, "cleanup_proposal_staging", lambda sid, proposal_id=None: None)
    from app.core.config import settings
    monkeypatch.setattr(settings, "CEGIS_MAX_REPAIRS", 0)

    from app.core.database import async_session_factory
    async with async_session_factory() as db:
        db.add(User(id=user_id, email=f"limit_{user_id.hex[:6]}@test.local", role=UserRole.STUDENT, hashed_password="x"))
        await db.commit()

    chat = FakeChat([
        function_response("terraform_write_file", {"file_path": "main.tf", "content": "# bad"}),
        text_response("Rejected."),
    ])
    events = []
    async for sse in run_agent_stream("unsafe change", str(user_id), model=FakeModel(chat)):
        for line in sse.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))

    assert not [e for e in events if e["type"] == "approval_required"]

    async with async_session_factory() as db:
        from sqlalchemy import select
        actions = list((await db.execute(select(PendingAction).where(PendingAction.user_id == user_id))).scalars())
        assert actions == []


@pytest.mark.asyncio
async def test_verification_exception_cleans_staging(monkeypatch, tmp_path):
    user_id = uuid.uuid4()

    async def fake_verify(*args, **kwargs):
        raise RuntimeError("deterministic verifier failure")

    monkeypatch.setattr("app.verification.verifier_service.verify_proposal", fake_verify)
    monkeypatch.setattr(staging_service, "stage_terraform_file", lambda **kwargs: tmp_path / "main.tf")
    cleaned = []
    monkeypatch.setattr(
        staging_service,
        "cleanup_proposal_staging",
        lambda sid, proposal_id=None: cleaned.append((str(sid), str(proposal_id))),
    )

    from app.core.database import async_session_factory
    async with async_session_factory() as db:
        db.add(User(id=user_id, email=f"exception_{user_id.hex[:6]}@test.local", role=UserRole.STUDENT, hashed_password="x"))
        await db.commit()

    chat = FakeChat([
        function_response("terraform_write_file", {"file_path": "main.tf", "content": "# bad"}),
        text_response("Stopped safely."),
    ])
    events = []
    async for sse in run_agent_stream("exception case", str(user_id), model=FakeModel(chat)):
        for line in sse.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))

    assert cleaned
    assert not [e for e in events if e["type"] == "approval_required"]


def test_repair_feedback_keeps_complete_hint_strings():
    from app.services.ai_service import _cegis_repair_feedback

    bundle = FakeVerificationBundle(
        sat=False,
        risk_score=91.0,
        risk_tier="CRITICAL",
        offending_files=["k8s/deployment.yaml"],
        offending_nodes=["k8s-workload:demo"],
        violations=[FakeWitness()],
    )
    feedback = _cegis_repair_feedback(
        bundle,
        attempt=1,
        maximum_attempts=3,
        tool_name="k8s_apply_manifest",
    )
    assert feedback["repair_targets"] == ["Reduce replicas"]


def test_separate_proposals_keep_isolated_staging(tmp_path, monkeypatch):
    staging_root = tmp_path / "staging"
    monkeypatch.setattr("app.core.config.settings.STAGING_ROOT", str(staging_root))
    session_id = uuid.uuid4()
    proposal_a = uuid.uuid4()
    proposal_b = uuid.uuid4()

    real_iac = tmp_path / "iac"
    real_iac.mkdir()
    (real_iac / "base.tf").write_text("# base")

    staging_service.stage_terraform_file(
        session_id, "a.tf", "# proposal-a", real_iac, proposal_a
    )
    staging_service.stage_terraform_file(
        session_id, "b.tf", "# proposal-b", real_iac, proposal_b
    )

    a_root = staging_service.get_staged_iac_root(session_id, proposal_a)
    b_root = staging_service.get_staged_iac_root(session_id, proposal_b)
    assert (a_root / "a.tf").read_text() == "# proposal-a"
    assert (b_root / "b.tf").read_text() == "# proposal-b"

    staging_service.cleanup_proposal_staging(session_id, proposal_a)
    assert not (staging_root / str(session_id).replace("-", "") / "proposals" / str(proposal_a).replace("-", "")).exists()
    assert (b_root / "b.tf").read_text() == "# proposal-b"


@pytest.mark.asyncio
async def test_independent_successful_proposals_get_different_ids(monkeypatch, tmp_path):
    user_id = uuid.uuid4()
    verified_proposal_ids = []

    async def fake_verify(*args, **kwargs):
        verified_proposal_ids.append(str(kwargs["proposal_id"]))
        return FakeVerificationBundle(sat=True, risk_score=10.0, risk_tier="LOW")

    monkeypatch.setattr("app.verification.verifier_service.verify_proposal", fake_verify)
    monkeypatch.setattr(staging_service, "stage_terraform_file", lambda **kwargs: tmp_path / "main.tf")

    from app.core.database import async_session_factory
    async with async_session_factory() as db:
        db.add(User(id=user_id, email=f"independent_{user_id.hex[:6]}@test.local", role=UserRole.STUDENT, hashed_password="x"))
        await db.commit()

    chat = FakeChat([
        function_response("terraform_write_file", {"file_path": "one.tf", "content": "# one"}),
        function_response("terraform_write_file", {"file_path": "two.tf", "content": "# two"}),
        text_response("Both queued."),
    ])
    events = []
    async for sse in run_agent_stream("write two independent files", str(user_id), model=FakeModel(chat)):
        for line in sse.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))

    assert len(verified_proposal_ids) == 2
    assert verified_proposal_ids[0] != verified_proposal_ids[1]
    assert len([e for e in events if e["type"] == "approval_required"]) == 2


@pytest.mark.asyncio
async def test_kubernetes_manifest_is_exactly_staged_verified_and_retained(monkeypatch, tmp_path):
    from app.core.database import async_session_factory
    from app.core.config import settings
    from app.services import approval_service

    user_id = uuid.uuid4()
    guide_id = uuid.uuid4()
    manifest = (
        "apiVersion: apps/v1\n"
        "kind: Deployment\n"
        "metadata:\n  name: demo\n"
        "spec:\n  replicas: 2\n"
    )

    staging_root = tmp_path / "staging"
    monkeypatch.setattr(settings, "STAGING_ROOT", str(staging_root))

    verified_manifests = []

    async def fake_verify(db, agent_session_id, authenticated_user_id, proposed_tool_name,
                         proposed_tool_params=None, project_id=None, proposal_id=None):
        roots = staging_service.resolve_effective_roots(agent_session_id, proposal_id)
        staged_k8s = roots["staged"]["k8s_root"]
        files = list(staged_k8s.rglob("*.yaml"))
        staged_matches = [
            path.read_text(encoding="utf-8")
            for path in files
            if path.read_text(encoding="utf-8") == manifest
        ]
        assert len(staged_matches) == 1
        staged_manifest = staged_matches[0]
        verified_manifests.append(staged_manifest)
        return FakeVerificationBundle(sat=True, risk_score=12.0, risk_tier="LOW")

    monkeypatch.setattr("app.verification.verifier_service.verify_proposal", fake_verify)

    async with async_session_factory() as db:
        db.add_all([
            User(id=user_id, email=f"k8s_{user_id.hex[:6]}@test.local", role=UserRole.STUDENT, hashed_password="x"),
            User(id=guide_id, email=f"guide_{guide_id.hex[:6]}@test.local", role=UserRole.GUIDE, hashed_password="x"),
        ])
        await db.commit()

    chat = FakeChat([
        function_response("k8s_apply_manifest", {"namespace": "dev", "manifest_yaml": manifest}),
        text_response("Manifest queued."),
    ])
    events = []
    async for sse in run_agent_stream("apply the manifest", str(user_id), model=FakeModel(chat)):
        for line in sse.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))

    approvals = [e for e in events if e["type"] == "approval_required"]
    assert len(approvals) == 1
    assert verified_manifests == [manifest]

    async with async_session_factory() as db:
        actions = list((await db.execute(
            PendingAction.__table__.select().where(PendingAction.user_id == user_id)
        )))
        action = await db.get(PendingAction, uuid.UUID(str(approvals[0]["data"]["action_id"])))
        assert action is not None
        assert action.tool_params["manifest_yaml"] == manifest

        class MockKubernetesResult:
            success = True

            def to_dict(self):
                return {"success": True, "data": {"applied": ["Deployment/demo"]}}

        dispatched = []

        async def mock_dispatch(tool_name, params, ctx=None):
            dispatched.append((tool_name, dict(params), ctx))
            return MockKubernetesResult()

        monkeypatch.setattr(approval_service.registry, "dispatch", mock_dispatch)
        approved = await approval_service.approve_action(db, action.id, guide_id)
        await db.commit()

        assert approved is not None
        assert dispatched[0][0] == "k8s_apply_manifest"
        assert dispatched[0][1]["manifest_yaml"] == manifest


@pytest.mark.asyncio
async def test_sat_high_risk_is_not_approved(monkeypatch, tmp_path):
    user_id = uuid.uuid4()

    async def fake_verify(*args, **kwargs):
        return FakeVerificationBundle(sat=True, risk_score=95.0, risk_tier="CRITICAL")

    monkeypatch.setattr("app.verification.verifier_service.verify_proposal", fake_verify)
    monkeypatch.setattr(staging_service, "stage_terraform_file", lambda **kwargs: tmp_path / "main.tf")

    from app.core.database import async_session_factory
    async with async_session_factory() as db:
        db.add(User(id=user_id, email=f"risk_{user_id.hex[:6]}@test.local", role=UserRole.STUDENT, hashed_password="x"))
        await db.commit()

    chat = FakeChat([
        function_response("terraform_write_file", {"file_path": "main.tf", "content": "# risky"}),
        text_response("Stopped."),
    ])
    events = []
    async for sse in run_agent_stream("apply risky change", str(user_id), model=FakeModel(chat)):
        for line in sse.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))

    assert not [e for e in events if e["type"] == "approval_required"]

    async with async_session_factory() as db:
        actions = list((await db.execute(
            PendingAction.__table__.select().where(PendingAction.user_id == user_id)
        )))
        assert actions == []


@pytest.mark.asyncio
async def test_bundle_to_dict_serializes_paths_to_json(verifier_db, tmp_path, monkeypatch):
    iac = tmp_path / "iac"
    wf = tmp_path / ".github" / "workflows"
    k8s = tmp_path / "k8s"
    iac.mkdir(parents=True)
    wf.mkdir(parents=True)
    k8s.mkdir(parents=True)
    (iac / "main.tf").write_text('variable "name" { default = "demo" }\n')

    user = User(email="json@example.edu", role=UserRole.STUDENT, hashed_password="x")
    verifier_db.add(user)
    await verifier_db.commit()

    monkeypatch.setattr(
        staging_service,
        "resolve_effective_roots",
        lambda sid, proposal_id=None: {
            "baseline": {"iac_root": iac, "workflows_root": wf, "k8s_root": k8s},
            "staged": {"iac_root": iac, "workflows_root": wf, "k8s_root": k8s},
        },
    )

    bundle = await verifier_service.verify_proposal(
        db=verifier_db,
        agent_session_id=uuid.uuid4(),
        authenticated_user_id=user.id,
        proposed_tool_name="workflow_write",
        proposed_tool_params={"workflow_name": "demo.yml", "content": "name: Demo\non: [workflow_dispatch]\njobs: {}\n"},
    )
    serialized = json.dumps(bundle.to_dict())
    assert isinstance(bundle.to_dict()["user_context"].get("repository_root"), str)
    assert "repository_root" in serialized
