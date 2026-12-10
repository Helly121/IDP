"""
Tests for OpenAI-compatible LLM adapter (Groq), daily-quota fail-fast,
compound retry delay parsing, and preloaded initial read context.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.mcp_servers.base import ToolCategory, ToolDefinition, ToolParameter
from app.mcp_servers.registry import registry
from app.models.user import UserRole
from app.services import ai_service
from app.services.llm_adapter import (
    GROQ_DEFAULT_BASE_URL,
    OpenAICompatibleChat,
    OpenAIProviderConfig,
    ProviderRateLimitError,
    resolve_openai_provider_config,
)


def test_openai_tool_declaration_schema():
    td = ToolDefinition(
        name="policy_estimate_cost",
        description="Estimate monthly cost",
        parameters=[
            ToolParameter(name="replicas", type="integer", description="Replica count"),
            ToolParameter(name="db_type", type="string", description="DB", required=False, enum=["postgres", "none"]),
        ],
        category=ToolCategory.POLICY,
    )
    decl = td.to_openai_declaration()
    assert decl["type"] == "function"
    fn = decl["function"]
    assert fn["name"] == "policy_estimate_cost"
    assert fn["parameters"]["type"] == "object"
    assert fn["parameters"]["properties"]["replicas"]["type"] == "integer"
    assert fn["parameters"]["properties"]["db_type"]["enum"] == ["postgres", "none"]
    assert fn["parameters"]["required"] == ["replicas"]

    registry.initialize()
    policy_tools = registry.get_openai_declarations({ToolCategory.POLICY})
    assert any(item["function"]["name"] == "policy_estimate_cost" for item in policy_tools)


def test_resolve_openai_provider_config_for_groq(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "groq")
    monkeypatch.setattr(settings, "GROQ_API_KEY", "gsk_test_key")
    monkeypatch.setattr(settings, "GROQ_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "")
    monkeypatch.setattr(settings, "LLM_API_KEY", "")
    monkeypatch.setattr(settings, "LLM_MODEL", "")

    cfg = resolve_openai_provider_config()
    assert cfg is not None
    assert cfg.provider == "groq"
    assert cfg.base_url == GROQ_DEFAULT_BASE_URL
    assert cfg.api_key == "gsk_test_key"
    assert cfg.model_name == "openai/gpt-oss-120b"
    assert resolve_openai_provider_config("gemini") is None


def test_extract_retry_delay_handles_compound_hours_and_daily_quota():
    exc = Exception(
        "429 Quota exceeded. GenerateRequestsPerDayPerProjectPerModel-FreeTier. "
        "Please retry in 22h1m23.4s."
    )
    parsed = ai_service._extract_retry_delay(exc, 2.0)
    assert parsed == pytest.approx(22 * 3600 + 60 + 23.4, rel=1e-3)
    assert ai_service._is_daily_quota_error(exc) is True

    transient = Exception("429 Rate limit reached, try again in 4.5s")
    assert ai_service._extract_retry_delay(transient, 2.0) == 4.5
    assert ai_service._is_daily_quota_error(transient) is False


@pytest.mark.asyncio
async def test_openai_compatible_chat_tool_loop_and_compaction(monkeypatch):
    sent_payloads: list[dict] = []

    class FakeResp:
        def __init__(self, status_code: int, payload: dict, headers: dict | None = None):
            self.status_code = status_code
            self._payload = payload
            self.headers = headers or {}
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    turn_responses = iter([
        FakeResp(
            200,
            {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "call_cost_1",
                            "type": "function",
                            "function": {
                                "name": "policy_estimate_cost",
                                "arguments": json.dumps({"replicas": 2, "db_type": "postgres"}),
                            },
                        }],
                    }
                }],
                "usage": {"prompt_tokens": 120, "completion_tokens": 20, "total_tokens": 140},
            },
        ),
        FakeResp(
            200,
            {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "call_cost_2",
                            "type": "function",
                            "function": {
                                "name": "policy_estimate_cost",
                                "arguments": json.dumps({"replicas": 3, "db_type": "none"}),
                            },
                        }],
                    }
                }],
                "usage": {"prompt_tokens": 180, "completion_tokens": 20, "total_tokens": 200},
            },
        ),
        FakeResp(
            200,
            {
                "choices": [{"message": {"role": "assistant", "content": "Estimated cost ready."}}],
                "usage": {"prompt_tokens": 150, "completion_tokens": 12, "total_tokens": 162},
            },
        ),
    ])

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, headers=None, json=None):
            import copy
            sent_payloads.append(copy.deepcopy(json))
            return next(turn_responses)

    monkeypatch.setattr("app.services.llm_adapter.httpx.AsyncClient", FakeAsyncClient)

    from google.generativeai import protos

    chat = OpenAICompatibleChat(
        config=OpenAIProviderConfig(
            provider="groq",
            base_url=GROQ_DEFAULT_BASE_URL,
            api_key="gsk_fake",
            model_name="openai/gpt-oss-120b",
        ),
        tools=[ToolDefinition(name="policy_estimate_cost", description="Cost", parameters=[]).to_openai_declaration()],
        system_instruction="Be concise.",
    )

    resp1 = await chat.send_message_async("Estimate cost")
    assert resp1.candidates[0].content.parts[0].function_call.name == "policy_estimate_cost"

    long_tool_payload = {"result": {"success": True, "data": {"notes": "A" * 500}}}
    resp2 = await chat.send_message_async([
        protos.Part(
            function_response=protos.FunctionResponse(
                name="policy_estimate_cost",
                response=long_tool_payload,
            )
        )
    ])
    assert resp2.candidates[0].content.parts[0].function_call.name == "policy_estimate_cost"
    # Latest tool turn stays full in payload 2
    assert "A" * 500 in sent_payloads[1]["messages"][-1]["content"]

    resp3 = await chat.send_message_async([
        protos.Part(
            function_response=protos.FunctionResponse(
                name="policy_estimate_cost",
                response={"result": {"success": True, "data": {"total_monthly_cost_usd": 7.5}}},
            )
        )
    ])
    assert resp3.candidates[0].content.parts[0].text == "Estimated cost ready."
    # Older tool turn from iteration 1 is compacted before turn 3
    older_tool_msgs = [m for m in sent_payloads[2]["messages"] if m.get("role") == "tool"]
    assert "(older turn output compacted)]" in older_tool_msgs[0]["content"]
    assert "total_monthly_cost_usd" in older_tool_msgs[1]["content"]


@pytest.mark.asyncio
async def test_daily_quota_fails_fast_without_sleeping(monkeypatch):
    calls = 0

    class DailyQuotaChat:
        async def send_message_async(self, content):
            nonlocal calls
            calls += 1
            raise ProviderRateLimitError(
                "groq rate limit (429): requests per day exceeded, retry in 22h1m10s",
                status_code=429,
                retry_after=79270.0,
                is_daily_quota=True,
            )

    class DailyQuotaModel:
        def start_chat(self, history=None):
            return DailyQuotaChat()

    events = []
    async for sse in ai_service.run_agent_stream("Test daily fail fast", str(uuid.uuid4()), model=DailyQuotaModel()):
        for line in sse.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))

    assert calls == 1
    errors = [e for e in events if e.get("type") == "error"]
    assert len(errors) == 1
    assert "daily quota" in errors[0]["data"]["message"].lower()


def test_build_preloaded_read_context_is_category_scoped(monkeypatch, tmp_path):
    iac_dir = tmp_path / "iac"
    dev_dir = iac_dir / "environments" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "main.tf").write_text('module "student_demo" {\n  max_pods = "10"\n}\n')
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ci-cd.yml").write_text("name: CI\n")
    k8s_dir = tmp_path / "k8s" / "base"
    k8s_dir.mkdir(parents=True)
    (k8s_dir / "deployment.yaml").write_text("kind: Deployment\n")

    monkeypatch.setattr(settings, "resolve_iac_dir", lambda: iac_dir)
    monkeypatch.setattr(settings, "resolve_workflows_dir", lambda: wf_dir)
    monkeypatch.setattr(settings, "resolve_k8s_dir", lambda: tmp_path / "k8s")

    fake_user = SimpleNamespace(role=UserRole.STUDENT)
    tf_only = ai_service._build_preloaded_read_context(
        current_user=fake_user,
        projects=[],
        approved_replica_escalation=None,
        selected_categories={ToolCategory.POLICY, ToolCategory.TERRAFORM},
    )
    assert "role=student" in tf_only
    assert "max_replicas=3" in tf_only
    assert "environments/dev/main.tf" in tf_only
    assert "ci-cd.yml" not in tf_only
    assert "base/deployment.yaml" not in tf_only


@pytest.mark.asyncio
async def test_run_agent_stream_with_groq_provider_end_to_end(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "groq")
    monkeypatch.setattr(settings, "GROQ_API_KEY", "gsk_fake_key")
    monkeypatch.setattr(settings, "GROQ_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setattr(settings, "PRELOAD_READ_CONTEXT", True)
    ai_service._openai_model_cache.clear()

    seen_prompts: list[str] = []

    class FakeResp:
        def __init__(self, payload: dict):
            self.status_code = 200
            self._payload = payload
            self.headers = {}
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, headers=None, json=None):
            assert url == f"{GROQ_DEFAULT_BASE_URL}/chat/completions"
            assert headers["Authorization"] == "Bearer gsk_fake_key"
            seen_prompts.append(json["messages"][-1]["content"])
            return FakeResp({
                "choices": [{"message": {"role": "assistant", "content": "Groq response complete."}}],
                "usage": {"prompt_tokens": 95, "completion_tokens": 11, "total_tokens": 106},
            })

    monkeypatch.setattr("app.services.llm_adapter.httpx.AsyncClient", FakeAsyncClient)

    events = []
    async for sse in ai_service.run_agent_stream("Estimate cost for 2 replicas", str(uuid.uuid4())):
        for line in sse.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))

    assert any(
        e.get("type") == "final_response" and "Groq response complete." in e["data"]["message"]
        for e in events
    )
    assert "[Preloaded Policy & Quota Snapshot]" in seen_prompts[0]


def test_workflow_step_working_dir_and_env_namespace_caught_by_z3(tmp_path):
    from app.verification.graph_builder import UMIGBuilder, compute_graph_delta
    from app.verification.smt_verifier import SymbolicPolicyVerifier

    repo = tmp_path
    iac_dir = repo / "iac" / "environments" / "dev"
    iac_dir.mkdir(parents=True)
    (iac_dir / "main.tf").write_text('module "student_demo" {\n  source = "../../modules/k8s-namespace"\n  namespace_name = "idp-student-demo"\n  max_pods = "10"\n}\n')

    base_wf = repo / "base_wf"
    base_wf.mkdir(parents=True)
    staged_wf = repo / "staged_wf"
    staged_wf.mkdir(parents=True)
    (staged_wf / "demo-drift.yml").write_text(
        "name: Demo Drift\n"
        "on: [workflow_dispatch]\n"
        "jobs:\n"
        "  deploy_demo:\n"
        "    runs-on: ubuntu-latest\n"
        "    env:\n"
        "      NAMESPACE: ghost-namespace\n"
        "    steps:\n"
        "      - name: Validate\n"
        "        working-directory: iac/missing-dir\n"
        "        run: terraform validate\n"
    )

    g_base = UMIGBuilder(iac_root=repo / "iac", workflows_root=base_wf, k8s_root=None).build()
    g_staged = UMIGBuilder(iac_root=repo / "iac", workflows_root=staged_wf, k8s_root=None).build()
    delta = compute_graph_delta(g_base, g_staged)

    result = SymbolicPolicyVerifier().verify(
        g_staged,
        delta,
        {
            "role": "student",
            "user_id": str(uuid.uuid4()),
            "existing_replicas": 4,
            "repository_root": repo,
        },
    )
    assert result.sat is False
    rule_ids = {w.details.get("rule_id", "") for w in result.violations}
    assert any(rid.startswith(("R3_CI_DEPLOYMENT_NAMESPACE", "R5_CI_WORKING_DIRECTORY")) for rid in rule_ids)
    assert not any(rid.startswith("R1_TENANT_REPLICA_QUOTA") for rid in rule_ids)
    assert any(k.startswith("R3_CI_DEPLOYMENT_NAMESPACE") and v is False for k, v in result.checks.items())
    assert any(k.startswith("R5_CI_WORKING_DIRECTORY") and v is False for k, v in result.checks.items())
