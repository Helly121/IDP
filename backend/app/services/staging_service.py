"""
Staging Workspace Service for Keystone IDP AI Agent.

Manages isolated, per-session staging copies of IaC files and CI/CD workflows:
- When a mutating tool (terraform_write_file or workflow_write) is proposed,
  content is staged in a per-session staging tree while awaiting human approval.
- The staging tree copies the base iac/ directory (skipping .terraform and *.tfstate)
  and layers the proposed changes on top.
- Read and verify tools (fmt, init, validate, plan, get_file, list_files) run
  against this staging tree if staged files exist for the session.
- Automatically cleans up staging workspaces upon approval, rejection, or TTL expiration.
"""

from __future__ import annotations

import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from app.core.config import resolve_dir_with_fallback, settings

logger = logging.getLogger(__name__)


def get_staging_root() -> Path:
    """Resolve the base directory for staging workspaces."""
    p = Path(settings.STAGING_ROOT)
    if not p.is_absolute():
        p = Path.cwd() / p
    p.mkdir(parents=True, exist_ok=True)
    return p.resolve()


def get_session_dir(session_id: str | uuid.UUID) -> Path:
    """Return the isolated staging directory for a specific session."""
    sid_str = str(session_id).replace("-", "")
    return get_staging_root() / sid_str


def _is_expired(session_dir: Path) -> bool:
    """Check if a session staging directory has exceeded STAGING_TTL_MINUTES."""
    try:
        ttl_seconds = settings.STAGING_TTL_MINUTES * 60
        mtime = session_dir.stat().st_mtime
        return (time.time() - mtime) > ttl_seconds
    except OSError:
        return True


def cleanup_staging(session_id: str | uuid.UUID) -> None:
    """Clean up and remove the staging directory for a session."""
    try:
        sdir = get_session_dir(session_id)
        if sdir.exists():
            shutil.rmtree(sdir, ignore_errors=True)
            logger.info("Cleaned up staging directory for session %s", session_id)
    except Exception as e:
        logger.warning("Failed to clean up staging for session %s: %s", session_id, e)


def cleanup_expired_sessions() -> int:
    """Scan staging root and remove workspaces older than STAGING_TTL_MINUTES."""
    root = get_staging_root()
    count = 0
    if not root.exists():
        return 0

    for item in root.iterdir():
        if item.is_dir() and _is_expired(item):
            try:
                shutil.rmtree(item, ignore_errors=True)
                count += 1
            except Exception as e:
                logger.warning("Error pruning expired staging dir %s: %s", item, e)
    if count:
        logger.info("Pruned %d expired staging sessions", count)
    return count


def has_staged_files(session_id: str | uuid.UUID | None) -> bool:
    """Check whether an active, non-expired staging workspace exists for this session."""
    if not session_id:
        return False
    sdir = get_session_dir(session_id)
    if not sdir.exists():
        return False
    if _is_expired(sdir):
        cleanup_staging(session_id)
        return False
    return any(sdir.iterdir())


def has_staged_terraform(session_id: str | uuid.UUID | None) -> bool:
    """Check if the session has staged Terraform files."""
    if not session_id:
        return False
    iac_staged = get_session_dir(session_id) / "iac"
    if not iac_staged.exists():
        return False
    if _is_expired(get_session_dir(session_id)):
        cleanup_staging(session_id)
        return False
    return any(iac_staged.iterdir())


def has_staged_workflows(session_id: str | uuid.UUID | None) -> bool:
    """Check if the session has staged GitHub Actions workflow files."""
    if not session_id:
        return False
    wf_staged = get_session_dir(session_id) / ".github" / "workflows"
    if not wf_staged.exists():
        return False
    if _is_expired(get_session_dir(session_id)):
        cleanup_staging(session_id)
        return False
    return any(wf_staged.iterdir())


def has_staged_k8s(session_id: str | uuid.UUID | None) -> bool:
    """Check if the session has staged Kubernetes manifest files."""
    if not session_id:
        return False
    k8s_staged = get_session_dir(session_id) / "k8s"
    if not k8s_staged.exists():
        return False
    if _is_expired(get_session_dir(session_id)):
        cleanup_staging(session_id)
        return False
    return any(k8s_staged.iterdir())


def get_staged_iac_root(session_id: str | uuid.UUID | None) -> Path | None:
    """Return the path to the staged iac/ root directory if it exists."""
    if not session_id or not has_staged_terraform(session_id):
        return None
    return (get_session_dir(session_id) / "iac").resolve()


def get_staged_workflows_root(session_id: str | uuid.UUID | None) -> Path | None:
    """Return the path to the staged .github/workflows directory if it exists."""
    if not session_id or not has_staged_workflows(session_id):
        return None
    return (get_session_dir(session_id) / ".github" / "workflows").resolve()


def get_staged_k8s_root(session_id: str | uuid.UUID | None) -> Path | None:
    """Return the path to the staged k8s/ root directory if it exists."""
    if not session_id or not has_staged_k8s(session_id):
        return None
    return (get_session_dir(session_id) / "k8s").resolve()


def resolve_effective_roots(
    session_id: str | uuid.UUID | None = None,
    real_iac_root: Path | None = None,
    real_workflows_root: Path | None = None,
    real_k8s_root: Path | None = None,
) -> dict[str, dict[str, Path]]:
    """
    Resolve both baseline and effective (staged-overlaid) filesystem roots
    for iac/, .github/workflows/, and k8s/.
    """
    base_iac = (
        real_iac_root or resolve_dir_with_fallback(settings.IAC_DIR, "iac")
    ).resolve()
    base_workflows = (
        real_workflows_root
        or resolve_dir_with_fallback(settings.WORKFLOWS_DIR, ".github", "workflows")
    ).resolve()
    base_k8s = (real_k8s_root or settings.resolve_k8s_dir()).resolve()

    staged_iac = get_staged_iac_root(session_id) if session_id else None
    staged_workflows = get_staged_workflows_root(session_id) if session_id else None
    staged_k8s = get_staged_k8s_root(session_id) if session_id else None

    return {
        "baseline": {
            "iac": base_iac,
            "workflows": base_workflows,
            "k8s": base_k8s,
        },
        "staged": {
            "iac": (staged_iac or base_iac).resolve(),
            "workflows": (staged_workflows or base_workflows).resolve(),
            "k8s": (staged_k8s or base_k8s).resolve(),
        },
    }


def stage_terraform_file(
    session_id: str | uuid.UUID,
    file_path: str,
    content: str,
    real_iac_root: Path | None = None,
) -> Path:
    """
    Stage a proposed Terraform file in the session's staging workspace.
    Builds the initial copy from real_iac_root (skipping .terraform and *.tfstate)
    if the staging tree does not exist yet.
    """
    session_dir = get_session_dir(session_id)
    staged_iac = session_dir / "iac"

    if not staged_iac.exists():
        session_dir.mkdir(parents=True, exist_ok=True)
        if real_iac_root and real_iac_root.exists() and real_iac_root.is_dir():
            def _ignore_tf(path: str, names: list[str]) -> set[str]:
                ignored = set()
                for name in names:
                    if name == ".terraform" or name.endswith(".tfstate") or name.endswith(".tfstate.backup"):
                        ignored.add(name)
                return ignored

            shutil.copytree(real_iac_root, staged_iac, ignore=_ignore_tf)
            logger.info("Cloned base iac tree into staging workspace for session %s", session_id)
        else:
            staged_iac.mkdir(parents=True, exist_ok=True)

    # Safe path resolution within staged_iac
    clean_rel = file_path.strip().lstrip("/\\")
    target = (staged_iac / clean_rel).resolve()
    try:
        target.relative_to(staged_iac.resolve())
    except ValueError:
        raise PermissionError(
            f"Access denied: Path '{file_path}' escapes staging workspace '{staged_iac}'"
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")

    # Touch session directory to refresh TTL
    try:
        os.utime(session_dir, None)
    except OSError:
        pass

    logger.info("Staged Terraform file '%s' in session %s", file_path, session_id)
    return target


def stage_workflow_file(
    session_id: str | uuid.UUID,
    workflow_name: str,
    content: str,
    real_workflows_root: Path | None = None,
) -> Path:
    """
    Stage a proposed workflow file in the session's staging workspace.
    """
    session_dir = get_session_dir(session_id)
    staged_wf = session_dir / ".github" / "workflows"

    if not staged_wf.exists():
        session_dir.mkdir(parents=True, exist_ok=True)
        if real_workflows_root and real_workflows_root.exists() and real_workflows_root.is_dir():
            shutil.copytree(real_workflows_root, staged_wf)
            logger.info("Cloned base workflows into staging workspace for session %s", session_id)
        else:
            staged_wf.mkdir(parents=True, exist_ok=True)

    clean_name = workflow_name.strip().lstrip("/\\")
    if "/" in clean_name or "\\" in clean_name or ".." in clean_name:
        raise PermissionError(f"Access denied: Invalid workflow file name '{workflow_name}'")

    if not (clean_name.endswith(".yml") or clean_name.endswith(".yaml")):
        clean_name += ".yml"

    target = (staged_wf / clean_name).resolve()
    try:
        target.relative_to(staged_wf.resolve())
    except ValueError:
        raise PermissionError(
            f"Access denied: Path '{workflow_name}' escapes staging workspace '{staged_wf}'"
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")

    try:
        os.utime(session_dir, None)
    except OSError:
        pass

    logger.info("Staged workflow file '%s' in session %s", workflow_name, session_id)
    return target


def stage_terraform_patch(
    session_id: str | uuid.UUID,
    file_path: str,
    old_string: str,
    new_string: str,
    real_iac_root: Path | None = None,
) -> Path:
    """
    Apply a proposed patch to a Terraform file in the session's staging workspace.
    Initializes the staging tree if needed, ensures old_string exists exactly once,
    and applies the replacement.
    """
    session_dir = get_session_dir(session_id)
    staged_iac = session_dir / "iac"

    if not staged_iac.exists():
        session_dir.mkdir(parents=True, exist_ok=True)
        if real_iac_root and real_iac_root.exists() and real_iac_root.is_dir():
            def _ignore_tf(path: str, names: list[str]) -> set[str]:
                ignored = set()
                for name in names:
                    if name == ".terraform" or name.endswith(".tfstate") or name.endswith(".tfstate.backup"):
                        ignored.add(name)
                return ignored

            shutil.copytree(real_iac_root, staged_iac, ignore=_ignore_tf)
            logger.info("Cloned base iac tree into staging workspace for session %s", session_id)
        else:
            staged_iac.mkdir(parents=True, exist_ok=True)

    clean_rel = file_path.strip().lstrip("/\\")
    target = (staged_iac / clean_rel).resolve()
    try:
        target.relative_to(staged_iac.resolve())
    except ValueError:
        raise PermissionError(
            f"Access denied: Path '{file_path}' escapes staging workspace '{staged_iac}'"
        )

    if not target.exists() or not target.is_file():
        # Fallback check against real root if cloned tree didn't contain it
        if real_iac_root and (real_iac_root / clean_rel).is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(real_iac_root / clean_rel, target)
        else:
            raise FileNotFoundError(f"Terraform file not found to patch: '{file_path}'")

    content = target.read_text(encoding="utf-8")
    count = content.count(old_string)
    if count == 0:
        raise ValueError(f"Patch failed: old_string not found in '{file_path}'")
    if count > 1:
        raise ValueError(
            f"Patch failed: old_string occurs {count} times in '{file_path}'; must occur exactly once"
        )

    patched = content.replace(old_string, new_string, 1)
    target.write_text(patched, encoding="utf-8")

    try:
        os.utime(session_dir, None)
    except OSError:
        pass

    logger.info("Staged Terraform patch on '%s' in session %s", file_path, session_id)
    return target


def stage_workflow_patch(
    session_id: str | uuid.UUID,
    workflow_name: str,
    old_string: str,
    new_string: str,
    real_workflows_root: Path | None = None,
) -> Path:
    """
    Apply a proposed patch to a workflow file in the session's staging workspace.
    Fails if old_string is not found exactly once or if the result is invalid YAML.
    """
    import yaml

    session_dir = get_session_dir(session_id)
    staged_wf = session_dir / ".github" / "workflows"

    if not staged_wf.exists():
        session_dir.mkdir(parents=True, exist_ok=True)
        if real_workflows_root and real_workflows_root.exists() and real_workflows_root.is_dir():
            shutil.copytree(real_workflows_root, staged_wf)
            logger.info("Cloned base workflows into staging workspace for session %s", session_id)
        else:
            staged_wf.mkdir(parents=True, exist_ok=True)

    clean_name = workflow_name.strip().lstrip("/\\")
    if "/" in clean_name or "\\" in clean_name or ".." in clean_name:
        raise PermissionError(f"Access denied: Invalid workflow file name '{workflow_name}'")

    if not (clean_name.endswith(".yml") or clean_name.endswith(".yaml")):
        clean_name += ".yml"

    target = (staged_wf / clean_name).resolve()
    try:
        target.relative_to(staged_wf.resolve())
    except ValueError:
        raise PermissionError(
            f"Access denied: Path '{workflow_name}' escapes staging workspace '{staged_wf}'"
        )

    if not target.exists() or not target.is_file():
        if real_workflows_root and (real_workflows_root / clean_name).is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(real_workflows_root / clean_name, target)
        else:
            raise FileNotFoundError(f"Workflow file not found to patch: '{clean_name}'")

    content = target.read_text(encoding="utf-8")
    count = content.count(old_string)
    if count == 0:
        raise ValueError(f"Patch failed: old_string not found in '{clean_name}'")
    if count > 1:
        raise ValueError(
            f"Patch failed: old_string occurs {count} times in '{clean_name}'; must occur exactly once"
        )

    patched = content.replace(old_string, new_string, 1)

    # Validate YAML structure
    try:
        yaml.safe_load(patched)
    except yaml.YAMLError as ye:
        raise ValueError(f"YAML syntax error after patch: {ye}")

    target.write_text(patched, encoding="utf-8")

    try:
        os.utime(session_dir, None)
    except OSError:
        pass

    logger.info("Staged workflow patch on '%s' in session %s", clean_name, session_id)
    return target


def stage_k8s_manifest(
    session_id: str | uuid.UUID,
    manifest_path: str,
    content: str,
    real_k8s_root: Path | None = None,
) -> Path:
    """
    Stage a proposed Kubernetes manifest (e.g. from k8s_apply_manifest) in the
    session's staging workspace under k8s/.
    """
    session_dir = get_session_dir(session_id)
    staged_k8s = session_dir / "k8s"
    base_k8s = real_k8s_root if real_k8s_root is not None else settings.resolve_k8s_dir()

    if not staged_k8s.exists():
        session_dir.mkdir(parents=True, exist_ok=True)
        if base_k8s and base_k8s.exists() and base_k8s.is_dir():
            shutil.copytree(base_k8s, staged_k8s)
            logger.info("Cloned base k8s tree into staging workspace for session %s", session_id)
        else:
            staged_k8s.mkdir(parents=True, exist_ok=True)

    clean_rel = manifest_path.strip().lstrip("/\\")
    if not clean_rel:
        raise ValueError("manifest_path must not be empty")

    target = (staged_k8s / clean_rel).resolve()
    try:
        target.relative_to(staged_k8s.resolve())
    except ValueError:
        raise PermissionError(
            f"Access denied: Path '{manifest_path}' escapes staging workspace '{staged_k8s}'"
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")

    try:
        os.utime(session_dir, None)
    except OSError:
        pass

    logger.info("Staged K8s manifest '%s' in session %s", manifest_path, session_id)
    return target


def read_staged_k8s_manifest(
    session_id: str | uuid.UUID | None,
    manifest_path: str,
    real_k8s_root: Path | None = None,
) -> str:
    """
    Read a Kubernetes manifest from the session's staged k8s/ tree if present,
    falling back to the baseline k8s/ directory.
    """
    clean_rel = manifest_path.strip().lstrip("/\\")
    if not clean_rel:
        raise ValueError("manifest_path must not be empty")

    staged_root = get_staged_k8s_root(session_id) if session_id else None
    base_k8s = (real_k8s_root or settings.resolve_k8s_dir()).resolve()
    active_root = staged_root if staged_root is not None else base_k8s

    target = (active_root / clean_rel).resolve()
    try:
        target.relative_to(active_root)
    except ValueError:
        raise PermissionError(
            f"Access denied: Path '{manifest_path}' escapes k8s root '{active_root}'"
        )

    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Kubernetes manifest not found: '{manifest_path}'")

    return target.read_text(encoding="utf-8")
