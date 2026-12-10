"""
AI Agent Orchestrator â€” Gemini-powered agentic loop with MCP tool calling.

Replaces the previous static prompt-wrapper with an autonomous agent that:
1. Receives a user message
2. Sends it to Gemini with all MCP tool declarations
3. Processes function_call responses by dispatching to the correct MCP server
4. For read-only tools: executes immediately and feeds results back to Gemini
5. For mutating tools: creates a PendingAction and yields an approval_required event
6. Loops until Gemini produces a final text response
7. Yields structured SSE events at each step for the frontend to render live
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.database import async_session_factory
from app.models.project import Project
from app.models.user import User, UserRole
from app.mcp_servers.registry import registry
from app.schemas.agent import AgentEvent, AgentEventType
from app.services import approval_service, chat_history_service
from app.services.context_budget import (
    compact_for_model,
    compact_for_ui,
    compact_chat_history,
    truncate_head_tail,
)
from app.services.llm_adapter import (
    OpenAICompatibleModel,
    ProviderRateLimitError,
    resolve_openai_provider_config,
)

from app.mcp_servers.base import ToolCategory
from app.services.tool_router import select_tool_categories
from app.services import project_service

logger = logging.getLogger(__name__)

# Cache one GenerativeModel per frozenset of ToolCategory
_model_cache: dict[frozenset[ToolCategory], Any] = {}
_openai_model_cache: dict[tuple[str, str, str, frozenset[ToolCategory]], OpenAICompatibleModel] = {}


def _get_gemini_model(categories: frozenset[ToolCategory] | None = None) -> Any:
    """
    Build and cache a Gemini GenerativeModel configured specifically
    with the tool declarations for the given categories.
    """
    global _model_cache
    if not settings.GEMINI_API_KEY:
        return None

    cat_key = categories if categories is not None else frozenset(ToolCategory)

    if cat_key not in _model_cache:
        try:
            import google.generativeai as genai

            genai.configure(api_key=settings.GEMINI_API_KEY)

            # Build tool declarations filtered by selected categories
            tool_declarations = registry.get_gemini_declarations(set(cat_key))
            logger.info(
                "Initializing Gemini model for categories %s with %d tools (model: %s)",
                [c.value for c in cat_key],
                len(tool_declarations),
                settings.GEMINI_MODEL,
            )

            _model_cache[cat_key] = genai.GenerativeModel(
                settings.GEMINI_MODEL,
                tools=[{"function_declarations": tool_declarations}] if tool_declarations else None,
                system_instruction=_build_system_prompt(),
            )
        except Exception as e:
            logger.warning("Failed to initialize Gemini agent model: %s", e)
            return None

    return _model_cache[cat_key]


def _get_openai_compatible_model(
    categories: frozenset[ToolCategory] | None = None,
    provider_override: str | None = None,
) -> OpenAICompatibleModel | None:
    """Build and cache an OpenAI-compatible model (Groq, Ollama, OpenRouter, xAI)."""
    config = resolve_openai_provider_config(provider_override)
    if config is None:
        return None
    if config.require_api_key and not config.api_key:
        return None
    if not config.model_name:
        return None

    cat_key = categories if categories is not None else frozenset(ToolCategory)
    cache_key = (config.provider, config.base_url, config.model_name, cat_key)
    if cache_key not in _openai_model_cache:
        tool_declarations = registry.get_openai_declarations(set(cat_key))
        logger.info(
            "Initializing %s model (%s) for categories %s with %d tools",
            config.provider,
            config.model_name,
            [c.value for c in cat_key],
            len(tool_declarations),
        )
        _openai_model_cache[cache_key] = OpenAICompatibleModel(
            config=config,
            tools=tool_declarations,
            system_instruction=_build_system_prompt(),
        )
    return _openai_model_cache[cache_key]


def _get_agent_model(categories: frozenset[ToolCategory] | None = None) -> Any:
    """Select and cache the active LLM model based on settings.LLM_PROVIDER."""
    provider = (settings.LLM_PROVIDER or "gemini").strip().lower()
    if provider == "gemini":
        return _get_gemini_model(categories)
    return _get_openai_compatible_model(categories, provider)


def _is_rate_limit_error(exc: Exception) -> bool:
    """Check if exception represents an HTTP 429 or quota limit exhaustion."""
    if isinstance(exc, ProviderRateLimitError):
        return True
    try:
        from google.api_core import exceptions
        if isinstance(exc, exceptions.ResourceExhausted):
            return True
    except ImportError:
        pass
    if getattr(exc, "status_code", None) == 429 or getattr(exc, "code", None) == 429:
        return True
    exc_str = str(exc).lower()
    return "429" in exc_str or "resourceexhausted" in exc_str or "quota" in exc_str or "rate limit" in exc_str


def _extract_retry_delay(exc: Exception, default_delay: float) -> float:
    """Extract retry delay seconds from exception message or metadata if present."""
    retry_after = getattr(exc, "retry_after", None)
    if isinstance(retry_after, (int, float)) and retry_after >= 0:
        return float(retry_after)

    msg = str(exc)
    compound_match = re.search(
        r"(?:retry|try again)[-_\s]+(?:in|after)?[:\s]+(?:(\d+)\s*h)?\s*(?:(\d+)\s*m(?!s))?\s*([0-9.]+)\s*(?:s|seconds?)?",
        msg,
        re.IGNORECASE,
    )
    if compound_match and (compound_match.group(1) or compound_match.group(2)):
        try:
            hours = float(compound_match.group(1) or 0)
            minutes = float(compound_match.group(2) or 0)
            seconds = float(compound_match.group(3) or 0)
            return hours * 3600.0 + minutes * 60.0 + seconds
        except (ValueError, TypeError):
            pass

    match = re.search(r"(?:retry|try again)[-_\s]?(?:in|after)?[:\s]+([0-9.]+)\s*s?", msg, re.IGNORECASE)
    if match:
        try:
            return float(match.group(1))
        except (ValueError, TypeError):
            pass
    metadata = getattr(exc, "metadata", None)
    if metadata:
        for k, v in metadata:
            if "retry" in str(k).lower():
                try:
                    return float(v)
                except (ValueError, TypeError):
                    pass
    return default_delay


def _is_daily_quota_error(exc: Exception) -> bool:
    """Return True when the provider indicates daily quota exhaustion rather than transient RPM."""
    if getattr(exc, "is_daily_quota", False):
        return True
    msg_lower = str(exc).lower()
    if any(marker in msg_lower for marker in ("perday", "per day", "requests per day", "tokens per day")):
        return True
    return _extract_retry_delay(exc, 0.0) > 120.0


async def _send_chat_message_with_retry(
    chat: Any,
    content: Any,
    max_retries: int = 3,
) -> AsyncGenerator[tuple[str | None, Any | None], None]:
    """
    Send message asynchronously using SDK async method (chat.send_message_async),
    with thread pool fallback for synchronous chats.

    Handles quota/rate-limit errors (HTTP 429 / ResourceExhausted) by waiting an
    exact cooldown (default 60s) before automatically retrying without dropping context.
    Yields (sse_event_string, None) during retry waits so callers can stream THINKING events live.
    Yields (None, response) when successful.
    """
    import asyncio
    import inspect

    retries = 0
    while True:
        try:
            if hasattr(chat, "send_message_async"):
                resp = await chat.send_message_async(content)
            elif hasattr(chat, "send_message"):
                if inspect.iscoroutinefunction(chat.send_message):
                    resp = await chat.send_message(content)
                else:
                    resp = await asyncio.to_thread(chat.send_message, content)
            else:
                raise AttributeError("Chat session has no send_message or send_message_async method")
            yield (None, resp)
            return
        except Exception as e:
            if _is_rate_limit_error(e) and retries < max_retries and not _is_daily_quota_error(e):
                retries += 1
                cooldown = float(getattr(settings, "RATE_LIMIT_COOLDOWN_SECONDS", 60.0) or 60.0)
                extracted = _extract_retry_delay(e, cooldown)
                if extracted > 120.0:
                    raise
                delay = cooldown
                logger.warning(
                    "LLM rate limited (retry %d/%d). Waiting %.1f s before retry: %s",
                    retries,
                    max_retries,
                    delay,
                    e,
                )
                yield (
                    AgentEvent(
                        type=AgentEventType.THINKING,
                        data={
                            "message": f"AI quota was reached. Waiting {int(round(delay))}s before automatic retry ({retries}/{max_retries})..."
                        },
                        timestamp=datetime.now(timezone.utc),
                    ).to_sse(),
                    None,
                )
                await asyncio.sleep(delay)
            else:
                raise

def _build_system_prompt() -> str:
    """Concise system prompt for the Academic IDP DevOps agent."""
    return """You are the DevOps AI agent for the Academic Internal Developer Platform (IDP).
Assist users with Terraform (under iac/), GitHub Actions (under .github/workflows/), Kubernetes/ArgoCD deployments, diagnostics, and RBAC/cost policies.

Key Rules:
1. Mutating tools trigger HITL approval. Inform the user when actions are queued.
2. Terraform apply is NOT an MCP capability; deployments occur via approved CI/CD.
3. Keep Terraform scoped to iac/ and workflows to .github/workflows/.
4. workflow_write and workflow_patch validate YAML internally; do not call workflow_validate separately with them.
5. Use preloaded context first; batch independent tool calls in one turn and be concise."""


def _list_relative_files(root: Path, *, limit: int = 35, ignore_terraform: bool = False) -> list[str]:
    """List sorted relative file paths under root, bounded to preserve token budget."""
    if not root.exists() or not root.is_dir():
        return []
    found: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if ignore_terraform and (
            rel.startswith(".terraform/")
            or "/.terraform/" in rel
            or rel.endswith(".tfstate")
            or rel.endswith(".tfstate.backup")
        ):
            continue
        found.append(rel)
        if len(found) >= limit:
            break
    return found


def _build_preloaded_read_context(
    *,
    current_user: User | None,
    projects: list[Project],
    approved_replica_escalation: int | None,
    selected_categories: set[ToolCategory],
) -> str:
    """
    Build compact initial read context server-side before Call #1 so the LLM
    does not waste 2-3 API round-trips on `policy_get_user_role` and file listings.
    """
    from app.mcp_servers.policy_server import (
        GUIDE_MAX_REPLICAS,
        STUDENT_MAX_PROJECTS,
        STUDENT_MAX_REPLICAS,
    )

    sections: list[str] = []

    total_replicas = 0
    for project in projects:
        if project.deployments:
            latest = max(project.deployments, key=lambda d: d.created_at)
            total_replicas += int(latest.replicas or 0)
    role_name = current_user.role.value if current_user else "unknown"
    quota_parts = [
        f"role={role_name}",
        f"project_count={len(projects)}",
        f"total_replicas={total_replicas}",
        f"student_limits=(max_replicas={STUDENT_MAX_REPLICAS}, max_projects={STUDENT_MAX_PROJECTS})",
        f"guide_max_replicas={GUIDE_MAX_REPLICAS}",
    ]
    if approved_replica_escalation is not None:
        quota_parts.append(f"approved_replica_escalation={approved_replica_escalation}")
    sections.append("[Preloaded Policy & Quota Snapshot]\n" + ", ".join(quota_parts))

    if ToolCategory.TERRAFORM in selected_categories:
        iac_root = settings.resolve_iac_dir()
        iac_files = _list_relative_files(iac_root, limit=35, ignore_terraform=True)
        if iac_files:
            tf_block = "[Preloaded iac/ Workspace Files]\n" + "\n".join(f"- {f}" for f in iac_files)
            main_tf = iac_root / "environments" / "dev" / "main.tf"
            if main_tf.exists() and main_tf.is_file():
                try:
                    raw_main = main_tf.read_text(encoding="utf-8", errors="replace")
                    tf_block += (
                        "\n[Preloaded iac/environments/dev/main.tf excerpt]\n"
                        + truncate_head_tail(raw_main, 650, tool_name="terraform_get_file")
                    )
                except OSError:
                    pass
            sections.append(tf_block)

    if ToolCategory.CICD in selected_categories:
        wf_root = settings.resolve_workflows_dir()
        wf_files = _list_relative_files(wf_root, limit=25)
        if wf_files:
            sections.append(
                "[Preloaded .github/workflows/ Files]\n" + "\n".join(f"- {f}" for f in wf_files)
            )

    if ToolCategory.KUBERNETES in selected_categories or ToolCategory.ARGOCD in selected_categories:
        k8s_root = settings.resolve_k8s_dir()
        k8s_files = _list_relative_files(k8s_root, limit=25)
        if k8s_files:
            sections.append(
                "[Preloaded k8s/ Manifest Files]\n" + "\n".join(f"- {f}" for f in k8s_files)
            )

    return "\n\n".join(sections)

def _parse_persisted_sse_event(sse_str: str) -> dict[str, Any] | None:
    """Extract persistable SSE payload dict, dropping ephemeral `thinking` events."""
    for line in sse_str.splitlines():
        if line.startswith("data:"):
            try:
                payload = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                return None
            ev_type = payload.get("type")
            if not ev_type or ev_type == AgentEventType.THINKING.value:
                return None
            return {
                "type": ev_type,
                "data": payload.get("data") or {},
            }
    return None


async def run_agent_stream(
    message: str,
    user_id: str,
    project_id: str | None = None,
    session_id: str | None = None,
    model: Any = None,
    *,
    persist_user_turn: bool = True,
    system_notice: str | None = None,
) -> AsyncGenerator[str, None]:
    """
    Run the agentic loop, yield SSE events live, and persist per-service chat turns.
    """
    collected_events: list[dict[str, Any]] = []
    persistence_state = {"ready": False, "uid": None, "project_uuid": None}

    async for sse_str in _run_agent_stream_core(
        message=message,
        user_id=user_id,
        project_id=project_id,
        session_id=session_id,
        model=model,
        persist_user_turn=persist_user_turn,
        system_notice=system_notice,
        persistence_state=persistence_state,
    ):
        parsed = _parse_persisted_sse_event(sse_str)
        if parsed is not None:
            collected_events.append(parsed)
        yield sse_str

    if persistence_state["ready"] and collected_events and persistence_state["uid"] is not None:
        summary_content: str | None = None
        for ev in reversed(collected_events):
            if ev["type"] in (AgentEventType.FINAL_RESPONSE.value, AgentEventType.ERROR.value):
                msg_text = ev.get("data", {}).get("message")
                if msg_text:
                    summary_content = str(msg_text)
                    break
        try:
            async with async_session_factory() as db:
                await chat_history_service.append_message(
                    db,
                    user_id=persistence_state["uid"],
                    project_id=persistence_state["project_uuid"],
                    role="agent",
                    content=summary_content,
                    events=collected_events,
                )
                await db.commit()
        except Exception:
            logger.warning("Failed to persist agent response events", exc_info=True)


async def _run_agent_stream_core(
    message: str,
    user_id: str,
    project_id: str | None = None,
    session_id: str | None = None,
    model: Any = None,
    *,
    persist_user_turn: bool = True,
    system_notice: str | None = None,
    persistence_state: dict[str, Any] | None = None,
) -> AsyncGenerator[str, None]:
    """
    Core agentic loop yielding fully-formatted SSE strings (event + data + newlines).
    """
    sid = uuid.UUID(session_id) if session_id else uuid.uuid4()

    now = lambda: datetime.now(timezone.utc)

    # Yield: thinking
    yield AgentEvent(
        type=AgentEventType.THINKING,
        data={"message": "Analyzing your request and determining the best approach..."},
        timestamp=now(),
    ).to_sse()

    # Route minimal tool categories based on message intent
    selected_categories = select_tool_categories(message, target_project=project_id)
    cat_key = frozenset(selected_categories)

    if model is None:
        model = _get_agent_model(cat_key)

    if model is None:
        provider = (settings.LLM_PROVIDER or "gemini").strip().lower()
        missing_hint = (
            "GROQ_API_KEY"
            if provider == "groq"
            else "GEMINI_API_KEY"
            if provider == "gemini"
            else "LLM_BASE_URL / LLM_API_KEY"
        )
        yield AgentEvent(
            type=AgentEventType.ERROR,
            data={"message": f"AI agent is not available. Please configure {missing_hint}."},
            timestamp=now(),
        ).to_sse()
        return
    try:
        uid = uuid.UUID(user_id)
        target_project_id = uuid.UUID(project_id) if project_id else None
        async with async_session_factory() as db:
            projects = await project_service.list_projects(db, uid)
            current_user = await db.get(User, uid)
            approved_replica_escalation = (
                await approval_service.get_approved_replica_escalation(db, uid)
            )
            explicit_target_project = (
                await project_service.get_project_by_id(db, target_project_id)
                if target_project_id
                else None
            )
    except (ValueError, TypeError):
        yield AgentEvent(
            type=AgentEventType.ERROR,
            data={"message": "The user or selected service ID is invalid."},
            timestamp=now(),
        ).to_sse()
        return
    except Exception:
        logger.exception("Failed to load projects for agent context")
        yield AgentEvent(
            type=AgentEventType.ERROR,
            data={"message": "Unable to load your services. Please try again."},
            timestamp=now(),
        ).to_sse()
        return

    target_project = (
        next(
            (project for project in projects if project.id == target_project_id),
            None,
        )
        if target_project_id
        else None
    )
    if (
        target_project is None
        and explicit_target_project is not None
        and current_user is not None
        and current_user.role in (UserRole.GUIDE, UserRole.ADMIN)
    ):
        target_project = explicit_target_project

    if target_project_id and target_project is None:
        yield AgentEvent(
            type=AgentEventType.ERROR,
            data={"message": "The selected service was not found or is not accessible."},
            timestamp=now(),
        ).to_sse()
        return

    prior_chat_block = ""
    try:
        async with async_session_factory() as db:
            prior_messages = await chat_history_service.list_messages(
                db, uid, target_project_id, limit=20
            )
            prior_chat_block = chat_history_service.build_compact_conversation_history(
                prior_messages, max_turns=6
            )
            if persist_user_turn:
                await chat_history_service.append_message(
                    db,
                    user_id=uid,
                    project_id=target_project_id,
                    role="user",
                    content=message,
                )
            elif system_notice:
                await chat_history_service.append_message(
                    db,
                    user_id=uid,
                    project_id=target_project_id,
                    role="system_notice",
                    content=system_notice,
                )
            await db.commit()
            if persistence_state is not None:
                persistence_state["ready"] = True
                persistence_state["uid"] = uid
                persistence_state["project_uuid"] = target_project_id
    except Exception:
        logger.warning("Failed to load or persist service chat history", exc_info=True)

    def deployment_context(project: Project) -> str:
        latest = max(
            project.deployments,
            key=lambda deployment: deployment.created_at,
        ) if project.deployments else None
        if latest is None:
            return "deployment metadata: not recorded"
        return (
            f"status={latest.status.value}, replicas={latest.replicas}, "
            f"db_type={latest.db_type.value}, "
            f"cost_estimate_monthly_usd={latest.cost_estimate}, "
            f"namespace={latest.namespace or 'not set'}"
        )

    context_parts = [message, f"\n[Authenticated user ID: {uid}]"]
    if projects:
        context_parts.append("\n[User's saved services]")
        for project in projects:
            context_parts.append(
                f"- id={project.id}, name={project.service_name}, "
                f"language={project.language}, framework={project.framework or 'not specified'}, "
                f"{deployment_context(project)}"
            )
    else:
        context_parts.append("\n[User's saved services: none]")
    if target_project:
        context_parts.append(
            "\n[ACTIVE TARGET SERVICE — use this exact service configuration for the request]\n"
            f"id={target_project.id}, name={target_project.service_name}, "
            f"language={target_project.language}, "
            f"framework={target_project.framework or 'not specified'}, "
            f"{deployment_context(target_project)}"
        )
    if prior_chat_block:
        context_parts.append("\n" + prior_chat_block)

    try:
        if settings.PRELOAD_READ_CONTEXT:
            try:
                preloaded = _build_preloaded_read_context(
                    current_user=current_user,
                    projects=projects,
                    approved_replica_escalation=approved_replica_escalation,
                    selected_categories=selected_categories,
                )
                if preloaded:
                    context_parts.append("\n" + preloaded)
            except Exception:
                logger.warning("Failed to preload initial read context; continuing without it", exc_info=True)

        # Start a chat session for multi-turn tool calling
        chat = model.start_chat(history=[])
        response = None
        async for sse_event, resp in _send_chat_message_with_retry(chat, "\n".join(context_parts)):
            if sse_event:
                yield sse_event
            if resp is not None:
                response = resp

        if response is None:
            yield AgentEvent(
                type=AgentEventType.ERROR,
                data={"message": "No response received from AI model"},
                timestamp=now(),
            ).to_sse()
            return

        # Agentic loop: keep processing until we get a text response
        max_iterations = settings.AGENT_MAX_ITERATIONS
        iteration = 0
        seen_tool_calls: set[str] = set()
        cegis_state = CegisSequenceState()

        # Token usage tracking
        total_prompt_tokens = 0
        total_candidates_tokens = 0
        total_model_tokens = 0
        call_count = 0
        call_usages: list[dict[str, Any]] = []

        while iteration < max_iterations:
            iteration += 1

            # Extract usage metadata from response
            usage_meta = getattr(response, "usage_metadata", None)
            prompt_tokens = getattr(usage_meta, "prompt_token_count", 0) if usage_meta else 0
            candidates_tokens = getattr(usage_meta, "candidates_token_count", 0) if usage_meta else 0
            total_tokens = getattr(usage_meta, "total_token_count", prompt_tokens + candidates_tokens) if usage_meta else (prompt_tokens + candidates_tokens)

            call_count += 1
            total_prompt_tokens += prompt_tokens
            total_candidates_tokens += candidates_tokens
            total_model_tokens += total_tokens
            call_usages.append({
                "call_index": call_count,
                "iteration": iteration,
                "prompt_tokens": prompt_tokens,
                "candidates_tokens": candidates_tokens,
                "total_tokens": total_tokens,
            })

            logger.info(
                "Agent iteration %d token usage: prompt=%d, candidates=%d, total=%d",
                iteration,
                prompt_tokens,
                candidates_tokens,
                total_tokens,
            )

            # Check if the response contains function calls
            candidate = response.candidates[0] if response.candidates else None
            if candidate is None:
                yield AgentEvent(
                    type=AgentEventType.ERROR,
                    data={"message": "No response from AI model"},
                    timestamp=now(),
                ).to_sse()
                return

            parts = candidate.content.parts if candidate.content else []

            # Collect all function calls from this response
            function_calls = [p for p in parts if hasattr(p, "function_call") and p.function_call]
            text_parts = [p.text for p in parts if hasattr(p, "text") and p.text]

            # If we only have text (no function calls), this is the final response
            if not function_calls:
                final_text = "\n".join(text_parts) if text_parts else "I've completed the analysis."
                yield AgentEvent(
                    type=AgentEventType.FINAL_RESPONSE,
                    data={
                        "message": final_text,
                        "usage": {
                            "prompt_tokens": total_prompt_tokens,
                            "candidates_tokens": total_candidates_tokens,
                            "total_tokens": total_model_tokens,
                            "api_calls": call_count,
                            "iterations": iteration,
                            "calls": call_usages,
                        },
                    },
                    timestamp=now(),
                ).to_sse()
                return

            # Process each function call
            from google.generativeai import protos

            function_responses = []

            for fc_part in function_calls:
                fc = fc_part.function_call
                tool_name = fc.name
                tool_params = dict(fc.args) if fc.args else {}

                # Yield: tool_call event
                yield AgentEvent(
                    type=AgentEventType.TOOL_CALL,
                    data={
                        "tool_name": tool_name,
                        "params": tool_params,
                        "is_mutating": registry.is_mutating(tool_name),
                    },
                    timestamp=now(),
                ).to_sse()

                # Duplicate-call guard: check canonical JSON args
                canonical_args = json.dumps(tool_params, sort_keys=True, separators=(",", ":"))
                call_signature = f"{tool_name}:{canonical_args}"

                if call_signature in seen_tool_calls and tool_name not in PROTECTED_INFRASTRUCTURE_TOOLS:
                    logger.info("Duplicate tool call suppressed: %s", call_signature)
                    dup_message = "already retrieved above"
                    yield AgentEvent(
                        type=AgentEventType.TOOL_RESULT,
                        data={
                            "tool_name": tool_name,
                            "success": True,
                            "result": {"message": dup_message},
                        },
                        timestamp=now(),
                    ).to_sse()

                    function_responses.append(
                        protos.Part(
                            function_response=protos.FunctionResponse(
                                name=tool_name,
                                response={"result": dup_message},
                            )
                        )
                    )
                    continue

                seen_tool_calls.add(call_signature)

                # Check if this is a mutating tool
                if registry.is_mutating(tool_name) or tool_name in PROTECTED_INFRASTRUCTURE_TOOLS:
                    # For patch tools, apply patch to staged copy at proposal time.
                    # Fail immediately if old_string is not found exactly once.
                    stage_error = None
                    proposal_id = (
                        cegis_state.start()
                        if tool_name in PROTECTED_INFRASTRUCTURE_TOOLS
                        else uuid.uuid4()
                    )
                    try:
                        from app.services import staging_service
                        if tool_name == "terraform_patch_file":
                            from app.mcp_servers.terraform_server import _get_iac_root
                            staging_service.stage_terraform_patch(
                                session_id=sid,
                                proposal_id=proposal_id,
                                file_path=tool_params.get("file_path", ""),
                                old_string=tool_params.get("old_string", ""),
                                new_string=tool_params.get("new_string", ""),
                                real_iac_root=_get_iac_root(),
                            )
                        elif tool_name == "workflow_patch":
                            from app.mcp_servers.workflow_server import _get_workflows_root
                            staging_service.stage_workflow_patch(
                                session_id=sid,
                                proposal_id=proposal_id,
                                workflow_name=tool_params.get("file_path") or tool_params.get("workflow_name", ""),
                                old_string=tool_params.get("old_string", ""),
                                new_string=tool_params.get("new_string", ""),
                                real_workflows_root=_get_workflows_root(),
                            )
                        elif tool_name == "k8s_apply_manifest":
                            import hashlib

                            manifest = tool_params.get("manifest_yaml", "")
                            manifest_hash = hashlib.sha256(
                                manifest.encode("utf-8")
                            ).hexdigest()[:12]
                            staging_service.stage_k8s_file(
                                session_id=sid,
                                proposal_id=proposal_id,
                                file_path=f"manifests/{manifest_hash}.yaml",
                                content=manifest,
                                real_k8s_root=settings.resolve_k8s_dir(),
                            )
                        elif tool_name == "terraform_write_file":
                            from app.mcp_servers.terraform_server import _get_iac_root
                            staging_service.stage_terraform_file(
                                session_id=sid,
                                proposal_id=proposal_id,
                                file_path=tool_params.get("file_path", ""),
                                content=tool_params.get("content", ""),
                                real_iac_root=_get_iac_root(),
                            )
                        elif tool_name == "workflow_write":
                            from app.mcp_servers.workflow_server import _get_workflows_root
                            staging_service.stage_workflow_file(
                                session_id=sid,
                                proposal_id=proposal_id,
                                workflow_name=tool_params.get("workflow_name", ""),
                                content=tool_params.get("content", ""),
                                real_workflows_root=_get_workflows_root(),
                            )
                    except Exception as pe:
                        stage_error = str(pe)
                        logger.warning(
                            "Failed to stage proposal for %s: %s",
                            tool_name,
                            pe,
                        )

                    if stage_error:
                        from app.services import staging_service
                        staging_service.cleanup_proposal_staging(sid, proposal_id)
                        cegis_state.reset()

                        yield AgentEvent(
                            type=AgentEventType.TOOL_RESULT,
                            data={
                                "tool_name": tool_name,
                                "success": False,
                                "error": stage_error,
                            },
                            timestamp=now(),
                        ).to_sse()

                        function_responses.append(
                            protos.Part(
                                function_response=protos.FunctionResponse(
                                    name=tool_name,
                                    response={"error": stage_error},
                                )
                            )
                        )
                        continue

                    # Compile the original and staged infrastructure graphs.
                    verification_report = None
                    if tool_name in PROTECTED_INFRASTRUCTURE_TOOLS:
                        maximum_attempts = 1 + max(0, settings.CEGIS_MAX_REPAIRS)
                        try:
                            from app.verification.verifier_service import verify_proposal

                            async with async_session_factory() as db:
                                bundle = await verify_proposal(
                                    db=db,
                                    agent_session_id=sid,
                                    authenticated_user_id=uid,
                                    proposed_tool_name=tool_name,
                                    proposed_tool_params=tool_params,
                                    project_id=target_project_id,
                                    proposal_id=proposal_id,
                                )

                            verification_report = bundle.to_dict()
                            failed = (
                                not bundle.sat
                                or bundle.risk_score >= settings.BLAST_RADIUS_BLOCK_THRESHOLD
                            )
                            if failed:
                                if cegis_state.attempts >= maximum_attempts:
                                    from app.services import staging_service
                                    staging_service.cleanup_proposal_staging(sid, proposal_id)
                                    exhausted_attempt = cegis_state.attempts
                                    cegis_state.reset()
                                    rejection = {
                                        "status": "rejected",
                                        "reason": "CEGIS retry limit exhausted",
                                        "attempt": exhausted_attempt,
                                        "maximum_attempts": maximum_attempts,
                                        "sat": bundle.sat,
                                        "risk_score": bundle.risk_score,
                                        "risk_tier": bundle.risk_tier,
                                        "violations": [
                                            witness.to_dict()
                                            for witness in bundle.violations
                                        ],
                                        "offending_files": bundle.offending_files,
                                        "offending_nodes": bundle.offending_nodes,
                                        "message": "The proposal was hard-rejected and staging was cleaned; no approval was created.",
                                    }
                                    yield AgentEvent(
                                        type=AgentEventType.TOOL_RESULT,
                                        data={
                                            "tool_name": tool_name,
                                            "success": False,
                                            "error": "CEGIS retry limit exhausted",
                                            "verification_report": verification_report,
                                        },
                                        timestamp=now(),
                                    ).to_sse()
                                else:
                                    feedback = _cegis_repair_feedback(
                                        bundle,
                                        attempt=cegis_state.attempts,
                                        maximum_attempts=maximum_attempts,
                                        tool_name=tool_name,
                                    )
                                    yield AgentEvent(
                                        type=AgentEventType.VERIFICATION_FEEDBACK,
                                        data=feedback,
                                        timestamp=now(),
                                    ).to_sse()
                                    yield AgentEvent(
                                        type=AgentEventType.TOOL_RESULT,
                                        data={
                                            "tool_name": tool_name,
                                            "success": False,
                                            "error": "Formal verification or blast-radius check failed",
                                            "verification_report": verification_report,
                                        },
                                        timestamp=now(),
                                    ).to_sse()
                                    rejection = None
                                    function_responses.append(
                                        protos.Part(
                                            function_response=protos.FunctionResponse(
                                                name=tool_name,
                                                response=feedback,
                                            )
                                        )
                                    )
                                    continue

                                function_responses.append(
                                    protos.Part(
                                        function_response=protos.FunctionResponse(
                                            name=tool_name,
                                            response=rejection,
                                        )
                                    )
                                )
                                continue

                            cegis_state.reset()
                            yield AgentEvent(
                                type=AgentEventType.VERIFICATION_FEEDBACK,
                                data={
                                    "status": "verified",
                                    "tool_name": tool_name,
                                    "sat": bundle.sat,
                                    "risk_score": bundle.risk_score,
                                    "risk_tier": bundle.risk_tier,
                                    "offending_files": bundle.offending_files,
                                    "offending_nodes": bundle.offending_nodes,
                                },
                                timestamp=now(),
                            ).to_sse()
                        except Exception as ve:
                            logger.exception("Unified verification failed for %s", tool_name)
                            from app.services import staging_service
                            staging_service.cleanup_proposal_staging(sid, proposal_id)
                            cegis_state.reset()
                            verification_error = f"Graph verification failed safely: {ve}"
                            yield AgentEvent(
                                type=AgentEventType.TOOL_RESULT,
                                data={
                                    "tool_name": tool_name,
                                    "success": False,
                                    "error": verification_error,
                                },
                                timestamp=now(),
                            ).to_sse()
                            function_responses.append(
                                protos.Part(
                                    function_response=protos.FunctionResponse(
                                        name=tool_name,
                                        response={
                                            "status": "rejected",
                                            "error": verification_error,
                                            "message": "Staging was cleaned; no approval was created.",
                                        },
                                    )
                                )
                            )
                            continue

                    # Create a pending action and yield approval_required
                    async with async_session_factory() as db:
                        risk_score = (
                            verification_report.get("risk_score")
                            if isinstance(verification_report, dict)
                            else None
                        )
                        action = await approval_service.create_pending_action(
                            db=db,
                            session_id=sid,
                            proposal_id=(proposal_id if tool_name in PROTECTED_INFRASTRUCTURE_TOOLS else None),
                            user_id=uid,
                            tool_name=tool_name,
                            tool_params=tool_params,
                            risk_score=risk_score,
                            verification_report=verification_report,
                        )
                        await db.commit()

                        yield AgentEvent(
                            type=AgentEventType.APPROVAL_REQUIRED,
                            data={
                                "action_id": str(action.id),
                                "tool_name": tool_name,
                                "params": tool_params,
                                "risk_score": risk_score,
                                "risk_tier": (
                                    verification_report.get("risk_tier")
                                    if isinstance(verification_report, dict)
                                    else None
                                ),
                                "sat": (
                                    verification_report.get("sat")
                                    if isinstance(verification_report, dict)
                                    else None
                                ),
                                "message": (
                                    f"The action '{tool_name}' requires approval from a guide or admin. "
                                    f"Action ID: {action.id}"
                                ),
                            },
                            timestamp=now(),
                        ).to_sse()

                    # Feed back a "pending" result to Gemini so it can continue reasoning
                    function_responses.append(
                        protos.Part(
                            function_response=protos.FunctionResponse(
                                name=tool_name,
                                response={
                                    "result": {
                                        "status": "pending_approval",
                                        "action_id": str(action.id),
                                        "message": "This mutating action requires human approval before execution. The request has been queued.",
                                    }
                                },
                            )
                        )
                    )
                else:
                    # Read-only tool: execute exactly once with session and user context.
                    ctx = {
                        "user_id": str(uid) if uid else (str(user_id) if user_id else None),
                        "session_id": str(sid),
                        "proposal_id": str(cegis_state.proposal_id) if cegis_state.proposal_id else None,
                    }
                    if tool_name == "catalog_list_projects":
                        tool_params = {**tool_params, "user_id": str(uid)}
                    result = await registry.dispatch(tool_name, tool_params, ctx=ctx)
                    raw_result = result.to_dict()

                    # Yield: tool_result event using UI limit (UI_RESULT_MAX_CHARS)
                    ui_result = compact_for_ui(tool_name, raw_result)

                    # Yield: tool_result event
                    yield AgentEvent(
                        type=AgentEventType.TOOL_RESULT,
                        data={
                            "tool_name": tool_name,
                            "success": result.success,
                            "result": ui_result,
                        },
                        timestamp=now(),
                    ).to_sse()

                    # Feed compacted result to model using model limit (TOOL_RESULT_MAX_CHARS)
                    model_result = compact_for_model(tool_name, raw_result)
                    function_responses.append(
                        protos.Part(
                            function_response=protos.FunctionResponse(
                                name=tool_name,
                                response={"result": model_result},
                            )
                        )
                    )

            # History control: compact older function_response turns in chat.history to one-line stubs.
            # Latest iteration's function_responses stay full.
            # Model-role parts (thought signatures, tool calls) are NEVER touched.
            if hasattr(chat, "history") and isinstance(chat.history, list):
                compact_chat_history(chat.history)

            # Send all function responses back to Gemini asynchronously for the next iteration
            response = None
            async for sse_event, resp in _send_chat_message_with_retry(chat, function_responses):
                if sse_event:
                    yield sse_event
                if resp is not None:
                    response = resp

            if response is None:
                yield AgentEvent(
                    type=AgentEventType.ERROR,
                    data={"message": "No response received from AI model"},
                    timestamp=now(),
                ).to_sse()
                return

        # If we hit max iterations, yield a warning
        yield AgentEvent(
            type=AgentEventType.FINAL_RESPONSE,
            data={
                "message": "I've reached the maximum number of reasoning steps. Here's what I've found so far.",
                "usage": {
                    "prompt_tokens": total_prompt_tokens,
                    "candidates_tokens": total_candidates_tokens,
                    "total_tokens": total_model_tokens,
                    "api_calls": call_count,
                    "iterations": iteration,
                    "calls": call_usages,
                },
            },
            timestamp=now(),
        ).to_sse()

    except Exception as e:
        if _is_rate_limit_error(e):
            logger.error("AI quota exhausted: %s", e)
            err_msg = (
                "AI daily quota was reached for the active provider. Switch LLM_PROVIDER/model or try again after reset."
                if _is_daily_quota_error(e)
                else "AI quota was reached. Please wait a moment or try again later."
            )
            yield AgentEvent(
                type=AgentEventType.ERROR,
                data={"message": err_msg},
                timestamp=now(),
            ).to_sse()
            return

        logger.exception("Agent loop error")
        yield AgentEvent(
            type=AgentEventType.ERROR,
            data={"message": f"Agent encountered an error: {str(e)}"},
            timestamp=now(),
        ).to_sse()

PROTECTED_INFRASTRUCTURE_TOOLS = frozenset({
    "terraform_write_file",
    "terraform_patch_file",
    "workflow_write",
    "workflow_patch",
    "k8s_apply_manifest",
})


def _cegis_repair_feedback(
    bundle: Any,
    *,
    attempt: int,
    maximum_attempts: int,
    tool_name: str,
) -> dict[str, Any]:
    """Build a Gemini function-response payload from real verifier output."""
    violations: list[dict[str, Any]] = []
    for witness in getattr(bundle, "violations", []) or []:
        if hasattr(witness, "to_dict"):
            converted = witness.to_dict()
        elif isinstance(witness, dict):
            converted = dict(witness)
        else:
            converted = {"description": str(witness)}
        if isinstance(converted, dict):
            violations.append(converted)

    repair_targets: set[str] = set()
    for witness in violations:
        details = witness.get("details")
        if not isinstance(details, dict):
            continue
        hint = details.get("repair_hint")
        if isinstance(hint, str) and hint.strip():
            repair_targets.add(hint.strip())

    return {
        "status": "verification_failed",
        "tool_name": tool_name,
        "sat": bundle.sat,
        "attempt": attempt,
        "maximum_attempts": maximum_attempts,
        "violations": violations,
        "counterexamples": violations,
        "offending_files": bundle.offending_files,
        "offending_nodes": bundle.offending_nodes,
        "repair_targets": sorted(repair_targets),
        "risk_score": bundle.risk_score,
        "risk_tier": bundle.risk_tier,
        "risk_threshold": settings.BLAST_RADIUS_BLOCK_THRESHOLD,
        "instructions": (
            "Change only the offending configuration in the staged files. "
            "Submit one corrected tool proposal; it will be staged and verified again."
        ),
    }

@dataclass
class CegisSequenceState:
    """CEGIS state scoped to one run_agent_stream invocation and one proposal sequence."""

    active: bool = False
    attempts: int = 0
    proposal_id: uuid.UUID | None = None

    def start(self) -> uuid.UUID:
        if not self.active:
            self.active = True
            self.attempts = 1
            self.proposal_id = uuid.uuid4()
        else:
            self.attempts += 1
        return self.proposal_id or uuid.uuid4()

    def reset(self) -> None:
        self.active = False
        self.attempts = 0
        self.proposal_id = None


