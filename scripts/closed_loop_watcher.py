"""Fail-closed local Windows watcher for Autonomous Closed-Loop Simulation Repair.

Polls a sandbox FastAPI Bookings instance (default ``https://tori-sim.passistant.biz``),
sends heartbeats every 20s (extending active incident leases), claims pending
``SimulationRepairIncident`` records atomically, repairs backend defects inside an
isolated ephemeral git worktree using ``codex exec`` + ``pytest`` +
``verify_living_docs.py`` + ``codex exec review --uncommitted``, enforces a strict
backend-only path allowlist, pushes allowlist-only commits to ``origin/main``,
deploys backend containers without running ``alembic upgrade head``, verifies both
``GET /ready`` (200) and ``POST /api/admin/simulation/watcher/heartbeat`` (200),
and triggers ``POST /incidents/{id}/rewind-and-resume``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib import error as urllib_error
from urllib import request as urllib_request

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [closed-loop-watcher] %(levelname)s %(message)s",
)
logger = logging.getLogger("closed_loop_watcher")

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE_URL = "https://tori-sim.passistant.biz"
DEFAULT_HEARTBEAT_SECONDS = 20.0
DEFAULT_POLL_SECONDS = 10.0
DEFAULT_CODEX_MODEL = "gpt-5.6-luna"
DEFAULT_CODEX_REASONING_EFFORT = "medium"
DEFAULT_CODEX_TIMEOUT_SECONDS = 900
DEFAULT_GIT_FETCH_TIMEOUT_SECONDS = 180
DEFAULT_TEST_TIMEOUT_SECONDS = 300
DEFAULT_DEPLOY_TIMEOUT_SECONDS = 300
DEFAULT_HEALTH_TIMEOUT_SECONDS = 90
DEFAULT_WORKTREE_TIMEOUT_SECONDS = 300
MAX_FAILURE_REASON_CHARS = 2000

# Strict backend-only allowlist & hard-blocked paths (Audit Correction #2)
ALLOWED_PATH_PREFIXES: Tuple[str, ...] = ("app/", "tests/")
HARD_BLOCKED_EXACT_PATHS = frozenset(
    {
        "scripts/closed_loop_watcher.py",
        "scripts/start_closed_loop_watcher.ps1",
        "app/core/security.py",
        "app/api/deps.py",
        "pyproject.toml",
    }
)

FIX_OUTPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "root_cause_summary": {"type": "string"},
        "fix_summary": {"type": "string"},
        "tests_added_or_updated": {
            "type": "array",
            "items": {"type": "string"},
        },
        "commit_title": {"type": "string"},
    },
    "required": [
        "root_cause_summary",
        "fix_summary",
        "tests_added_or_updated",
        "commit_title",
    ],
    "additionalProperties": False,
}

_VERDICT_RE = re.compile(
    r"VERDICT:\s*(PASS WITH FINDINGS|PASS|FAIL)\b",
    re.IGNORECASE,
)


def resolve_codex_binary() -> Optional[str]:
    """Resolve ``codex.cmd`` or ``codex`` on PATH (Windows-safe, no shell interpolation)."""
    return shutil.which("codex.cmd") or shutil.which("codex")


def resolve_codex_model() -> str:
    """Resolve the Codex CLI model from ``CODEX_MODEL`` or the verified default."""
    return os.getenv("CODEX_MODEL", "").strip() or DEFAULT_CODEX_MODEL


def resolve_codex_reasoning_effort() -> str:
    """Resolve the Codex CLI reasoning effort from ``CODEX_REASONING_EFFORT`` or default."""
    return os.getenv("CODEX_REASONING_EFFORT", "").strip() or DEFAULT_CODEX_REASONING_EFFORT


def build_codex_exec_command(
    codex_bin: str,
    *,
    worktree_dir: Path,
    schema_path: Path,
    fix_out_path: Path,
    codex_model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> List[str]:
    """Build the fail-closed ``codex exec`` argv with an explicit verified model."""
    model = (codex_model or "").strip() or resolve_codex_model()
    effort = (reasoning_effort or "").strip() or resolve_codex_reasoning_effort()
    return [
        codex_bin,
        "exec",
        "-m",
        model,
        "-c",
        f'model_reasoning_effort="{effort}"',
        "--sandbox",
        "workspace-write",
        "--ephemeral",
        "-C",
        str(worktree_dir),
        "--output-schema",
        str(schema_path),
        "-o",
        str(fix_out_path),
        "-",
    ]


def build_codex_review_command(
    codex_bin: str,
    *,
    audit_out_path: Path,
    codex_model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> List[str]:
    """Build the fail-closed ``codex exec review --uncommitted`` argv with an explicit verified model."""
    model = (codex_model or "").strip() or resolve_codex_model()
    effort = (reasoning_effort or "").strip() or resolve_codex_reasoning_effort()
    return [
        codex_bin,
        "exec",
        "review",
        "--uncommitted",
        "--ephemeral",
        "-m",
        model,
        "-c",
        f'model_reasoning_effort="{effort}"',
        "-o",
        str(audit_out_path),
        "-",
    ]


def _fetch_origin_main(
    repo_root: Path,
    *,
    timeout: int = DEFAULT_GIT_FETCH_TIMEOUT_SECONDS,
    max_attempts: int = 2,
    retry_delay_seconds: float = 2.0,
) -> Tuple[bool, str]:
    """Run ``git fetch origin main`` with generous timeout and 1 retry on transient failure."""
    attempts = max(1, int(max_attempts))
    last_error = "git fetch origin main failed"
    for attempt in range(1, attempts + 1):
        try:
            proc = _run_subprocess(
                ["git", "fetch", "origin", "main"],
                cwd=repo_root,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            last_error = (
                f"git fetch origin main timed out after {timeout}s "
                f"(attempt {attempt}/{attempts}): {exc}"
            )
            logger.warning("%s", last_error)
            if attempt < attempts:
                if retry_delay_seconds > 0:
                    time.sleep(retry_delay_seconds)
                continue
            return False, last_error

        if proc.returncode == 0:
            return True, "ok"

        detail = (proc.stderr or proc.stdout).strip()
        last_error = (
            f"git fetch origin main failed (exit {proc.returncode}, "
            f"attempt {attempt}/{attempts}): {detail}"
        )
        logger.warning("%s", last_error)
        if attempt < attempts:
            if retry_delay_seconds > 0:
                time.sleep(retry_delay_seconds)
            continue
        return False, last_error

    return False, last_error


def resolve_python_binary(repo_root: Path = REPO_ROOT) -> str:
    """Resolve the workspace virtualenv Python interpreter."""
    win_venv = repo_root / ".venv" / "Scripts" / "python.exe"
    if win_venv.exists():
        return str(win_venv)
    posix_venv = repo_root / ".venv" / "bin" / "python"
    if posix_venv.exists():
        return str(posix_venv)
    return sys.executable


def normalize_repo_rel_path(raw_path: str) -> str:
    """Normalize a git-reported path to forward slashes without leading ``./``."""
    cleaned = raw_path.strip().strip('"').replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def validate_watcher_changed_files(changed_files: List[str]) -> Tuple[bool, str]:
    """Validate that every changed path is inside the strict backend-only allowlist.

    Allowed: ``app/**``, ``tests/**`` (including touched module ``README.md`` files
    under those directories).
    Rejected: ``frontend/**``, empty diffs, path traversal, and all hard-blocked
    paths (``.env*``, ``alembic/``, ``AGENTS.md``, ``scripts/closed_loop_watcher.py``,
    ``scripts/start_closed_loop_watcher.ps1``, ``app/core/security.py``,
    ``app/api/deps.py``, ``docker*``, ``pyproject.toml``, ``requirements*``).
    """
    if not changed_files:
        return False, "No files were modified by the repair attempt."

    for raw in changed_files:
        rel = normalize_repo_rel_path(raw)
        if not rel:
            return False, "Empty path entry in changed files."
        if rel.startswith("/") or (len(rel) >= 2 and rel[1] == ":"):
            return False, f"Absolute path is not allowed: {rel}"
        parts = rel.split("/")
        if ".." in parts:
            return False, f"Path traversal is not allowed: {rel}"

        lower = rel.lower()
        basename = parts[-1].lower()

        if lower in HARD_BLOCKED_EXACT_PATHS:
            return False, f"Hard-blocked path touched: {rel}"
        if basename.startswith(".env"):
            return False, f"Hard-blocked secret/env file touched: {rel}"
        if lower.startswith("alembic/"):
            return False, f"Hard-blocked migration path touched: {rel}"
        if basename == "agents.md":
            return False, f"Hard-blocked operating rules file touched: {rel}"
        if basename.startswith("docker"):
            return False, f"Hard-blocked Docker file touched: {rel}"
        if basename.startswith("requirements"):
            return False, f"Hard-blocked requirements file touched: {rel}"
        if lower.startswith("frontend/"):
            return False, f"Frontend path is out of autonomous watcher scope: {rel}"

        if not any(lower.startswith(prefix) for prefix in ALLOWED_PATH_PREFIXES):
            return False, f"Path outside autonomous backend allowlist: {rel}"

    return True, "ok"


def validate_deploy_command(deploy_cmd: str) -> Tuple[bool, str]:
    """Reject autonomous deploy commands that attempt to run Alembic migrations."""
    cleaned = (deploy_cmd or "").strip()
    if not cleaned:
        return False, "ORACLE_DEPLOY_CMD is not set."
    if re.search(r"\balembic\b", cleaned, re.IGNORECASE):
        return (
            False,
            "ORACLE_DEPLOY_CMD must omit 'alembic' (schema migrations are human-deployed only).",
        )
    return True, "ok"


def parse_audit_verdict(report_text: str) -> Optional[str]:
    """Extract the final ``VERDICT: PASS|PASS WITH FINDINGS|FAIL`` line."""
    matches = _VERDICT_RE.findall(report_text or "")
    if not matches:
        return None
    return matches[-1].upper()


def truncate_failure_reason(
    reason: str,
    *,
    max_chars: int = MAX_FAILURE_REASON_CHARS,
    head_chars: int = 160,
) -> str:
    """Truncate long failure reasons while preserving the prefix and trailing error lines."""
    text = reason or ""
    if len(text) <= max_chars:
        return text
    marker = "\n... [truncated] ...\n"
    if max_chars <= len(marker) + 16:
        return text[-max_chars:]
    safe_head = min(max(0, head_chars), max_chars - len(marker) - 16)
    tail_chars = max_chars - safe_head - len(marker)
    if safe_head == 0:
        return marker.lstrip("\n") + text[-(max_chars - len(marker.lstrip("\n"))):]
    return f"{text[:safe_head]}{marker}{text[-tail_chars:]}"


def build_worktree_add_command(
    worktree_dir: Path,
    *,
    ref: str = "origin/main",
) -> List[str]:
    """Build the Windows-safe, quiet detached ``git worktree add`` command."""
    return [
        "git",
        "-c",
        "core.longpaths=true",
        "worktree",
        "add",
        "--quiet",
        "--detach",
        str(worktree_dir),
        ref,
    ]


def _create_worktree(
    repo_root: Path,
    worktree_dir: Path,
    *,
    ref: str = "origin/main",
    timeout: int = DEFAULT_WORKTREE_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Create a detached ephemeral worktree with longpaths enabled and generous timeout."""
    return _run_subprocess(
        build_worktree_add_command(worktree_dir, ref=ref),
        cwd=repo_root,
        timeout=timeout,
    )


def _remove_worktree(
    repo_root: Path,
    worktree_dir: Path,
    *,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Force-remove an ephemeral worktree with Windows-safe longpaths and prune cleanup."""
    proc = _run_subprocess(
        ["git", "-c", "core.longpaths=true", "worktree", "remove", "--force", str(worktree_dir)],
        cwd=repo_root,
        timeout=timeout,
    )
    if proc.returncode == 0:
        return proc

    # Windows NTFS / AV scanners can briefly hold a handle on .git/worktrees/<name>
    # during removal; clean up any remaining worktree directory and prune metadata.
    if worktree_dir.exists():
        shutil.rmtree(worktree_dir, ignore_errors=True)
    for delay in (0.5, 1.5):
        time.sleep(delay)
        prune_proc = _run_subprocess(
            ["git", "-c", "core.longpaths=true", "worktree", "prune"],
            cwd=repo_root,
            timeout=60,
        )
        if prune_proc.returncode == 0 and not worktree_dir.exists():
            return prune_proc
    return proc


class SimulationApiClient:
    """Minimal stdlib HTTP client for sandbox simulation watcher endpoints."""

    def __init__(self, base_url: str, watcher_token: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.watcher_token = watcher_token
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        include_watcher_token: bool = True,
    ) -> Tuple[int, Optional[Dict[str, Any]], str]:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        if include_watcher_token:
            headers["X-Simulation-Watcher-Token"] = self.watcher_token
        body: Optional[bytes] = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")

        req = urllib_request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib_request.urlopen(req, timeout=self.timeout) as resp:
                status_code = resp.getcode()
                raw_text = resp.read().decode("utf-8", errors="replace")
        except urllib_error.HTTPError as exc:
            raw_text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
            return exc.code, None, raw_text
        except Exception as exc:
            return 0, None, str(exc)

        if not raw_text.strip():
            return status_code, None, ""
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = None
        return status_code, parsed, raw_text

    def send_heartbeat(
        self,
        *,
        watcher_id: str,
        active_incident_id: Optional[int] = None,
        claim_token: Optional[str] = None,
    ) -> Tuple[int, Optional[Dict[str, Any]], str]:
        payload: Dict[str, Any] = {"watcher_id": watcher_id}
        if active_incident_id is not None and claim_token:
            payload["active_incident_id"] = active_incident_id
            payload["claim_token"] = claim_token
        return self._request("POST", "/api/admin/simulation/watcher/heartbeat", payload)

    def check_ready(self) -> Tuple[int, str]:
        code, _, raw = self._request("GET", "/ready", include_watcher_token=False)
        return code, raw

    def claim_next_incident(
        self,
        *,
        watcher_id: str,
        lease_minutes: int = 20,
    ) -> Tuple[int, Optional[Dict[str, Any]], str]:
        return self._request(
            "POST",
            "/api/admin/simulation/incidents/claim-next",
            {"watcher_id": watcher_id, "lease_minutes": lease_minutes},
        )

    def patch_incident(
        self,
        incident_id: int,
        payload: Dict[str, Any],
    ) -> Tuple[int, Optional[Dict[str, Any]], str]:
        return self._request(
            "PATCH",
            f"/api/admin/simulation/incidents/{incident_id}",
            payload,
        )

    def rewind_and_resume(
        self,
        incident_id: int,
        claim_token: str,
    ) -> Tuple[int, Optional[Dict[str, Any]], str]:
        return self._request(
            "POST",
            f"/api/admin/simulation/incidents/{incident_id}/rewind-and-resume",
            {"claim_token": claim_token},
        )


class HeartbeatLoop:
    """Background daemon thread sending heartbeats and extending active incident leases."""

    def __init__(
        self,
        client: SimulationApiClient,
        watcher_id: str,
        interval_seconds: float = DEFAULT_HEARTBEAT_SECONDS,
    ) -> None:
        self._client = client
        self._watcher_id = watcher_id
        self._interval = max(5.0, float(interval_seconds))
        self._lock = threading.Lock()
        self._active_incident_id: Optional[int] = None
        self._claim_token: Optional[str] = None
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, name="watcher-heartbeat", daemon=True)

    def set_active_incident(
        self, incident_id: Optional[int], claim_token: Optional[str]
    ) -> None:
        with self._lock:
            self._active_incident_id = incident_id
            self._claim_token = claim_token

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=5.0)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                inc_id = self._active_incident_id
                token = self._claim_token
            code, _, raw = self._client.send_heartbeat(
                watcher_id=self._watcher_id,
                active_incident_id=inc_id,
                claim_token=token,
            )
            if code != 200:
                logger.warning("Heartbeat returned HTTP %s: %s", code, raw[:200])
            self._stop_event.wait(self._interval)


def _run_subprocess(
    cmd: List[str],
    *,
    cwd: Path,
    timeout: int,
    input_text: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        input=input_text,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        env=env,
        shell=False,
    )


def _collect_worktree_changed_files(worktree_dir: Path) -> List[str]:
    proc = _run_subprocess(
        ["git", "status", "--porcelain", "-uall"],
        cwd=worktree_dir,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git status failed: {proc.stderr.strip()}")
    files: List[str] = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        raw_path = line[3:].strip()
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1].strip()
        rel = normalize_repo_rel_path(raw_path)
        if rel:
            files.append(rel)
    return sorted(set(files))


def _build_repair_prompt(claim_payload: Dict[str, Any]) -> str:
    incident = claim_payload.get("incident") or {}
    details = claim_payload.get("error_details_json") or {}
    recent_events = (claim_payload.get("recent_events") or [])[:15]
    return (
        "You are repairing a verified runtime error captured by the FastAPI Bookings "
        "Lifecycle Simulation Harness in an isolated ephemeral git worktree.\n\n"
        "STRICT RULES:\n"
        "1. Fix ONLY the root cause in backend code (`app/**`, `tests/**`, and touched module `README.md` if needed).\n"
        "2. NEVER touch `frontend/**`, `.env*`, `alembic/`, `AGENTS.md`, `app/core/security.py`, "
        "`app/api/deps.py`, `scripts/closed_loop_watcher.py`, `docker*`, `pyproject.toml`, or `requirements*`.\n"
        "3. ZERO mocks, ZERO silent fallbacks, ZERO fake data, ZERO weakened auth/tenant isolation.\n"
        "4. Add or update a focused regression test in `tests/` proving the defect is fixed.\n"
        "5. Do NOT run `git commit` or `git push`; leave your minimal verified edits uncommitted.\n\n"
        "REPO LAYOUT POINTERS (jump directly to the relevant subsystem; do not scan the whole repo):\n"
        "- `app/services/assistant/`: LLM runtime loop (`runtime_service.py`), live tools (`tools.py`), prompt policy (`prompt_policy.py`)\n"
        "- `app/services/sms/`: SMS AI orchestrator (`ai_orchestrator.py`), inbound/outbound/arrival workers\n"
        "- `app/services/booking/`: availability engine (`availability_service.py`), conversational booking proposals (`conversational_booking_service.py`)\n"
        "- `app/services/simulation/`: lifecycle runner (`lifecycle_runner.py`), repair service (`repair_service.py`), checkpoints\n"
        "- `tests/`: focused pytest suites (e.g. `tests/test_soak_lifecycle_bugfixes.py`, `tests/test_simulation_closed_loop.py`)\n\n"
        f"INCIDENT #{incident.get('id')} (cycle {incident.get('cycle_number')}):\n"
        f"- Stage: {incident.get('stage')}\n"
        f"- Error Type: {claim_payload.get('error_type')}\n"
        f"- Error Summary: {incident.get('error_summary')}\n"
        f"- Fingerprint: {incident.get('error_fingerprint')}\n"
        f"- Error Details JSON:\n{json.dumps(details, indent=2)}\n\n"
        f"- Recent Simulation Events (newest first):\n{json.dumps(recent_events, indent=2)}\n"
    )


def _build_audit_prompt(incident: Dict[str, Any], changed_files: List[str]) -> str:
    return (
        f"Independent Code Inspector audit for closed-loop simulation incident #{incident.get('id')} "
        f"(stage={incident.get('stage')}).\n"
        f"Changed files: {', '.join(changed_files)}\n\n"
        "Audit the uncommitted git diff strictly for:\n"
        "1. Root-cause correctness against the incident error.\n"
        "2. Zero mocks, zero fake data, zero silent fallbacks (fail-closed mandate).\n"
        "3. Multi-tenant and sandbox isolation integrity.\n"
        "4. Zero unrelated edits or regressions.\n"
        "5. Focused regression test coverage.\n\n"
        "End your review with one exact final line: "
        "`VERDICT: PASS`, `VERDICT: PASS WITH FINDINGS`, or `VERDICT: FAIL`.\n"
    )


def _verify_oracle_health(
    client: SimulationApiClient,
    *,
    watcher_id: str,
    timeout_seconds: int = DEFAULT_HEALTH_TIMEOUT_SECONDS,
) -> Tuple[bool, str]:
    """Verify BOTH ``GET /ready`` (200) AND ``POST /watcher/heartbeat`` (200)."""
    deadline = time.monotonic() + timeout_seconds
    last_ready = "not checked"
    last_hb = "not checked"
    while time.monotonic() < deadline:
        ready_code, ready_raw = client.check_ready()
        last_ready = f"HTTP {ready_code}: {ready_raw[:160]}"
        if ready_code == 200:
            hb_code, _, hb_raw = client.send_heartbeat(watcher_id=watcher_id)
            last_hb = f"HTTP {hb_code}: {hb_raw[:160]}"
            if hb_code == 200:
                return True, "GET /ready=200 and POST /watcher/heartbeat=200"
        time.sleep(3.0)
    return (
        False,
        f"Post-deploy health verification failed (ready={last_ready}; heartbeat={last_hb})",
    )


def process_claimed_incident(
    *,
    client: SimulationApiClient,
    heartbeat: HeartbeatLoop,
    claim_payload: Dict[str, Any],
    watcher_id: str,
    codex_bin: str,
    python_bin: str,
    deploy_cmd: str,
    dry_run: bool = False,
    repo_root: Path = REPO_ROOT,
) -> bool:
    """Execute the full isolated-worktree repair, audit, push, deploy, and resume pipeline."""
    incident = claim_payload["incident"]
    incident_id = int(incident["id"])
    claim_token = str(claim_payload["claim_token"])

    heartbeat.set_active_incident(incident_id, claim_token)
    temp_root = Path(tempfile.mkdtemp(prefix=f"sim_repair_inc_{incident_id}_"))
    worktree_dir = temp_root / f"wt_{incident_id}_{os.getpid()}"
    worktree_created = False

    def _fail_incident(
        reason: str,
        *,
        changed_files: Optional[List[str]] = None,
        root_cause: Optional[str] = None,
        fix_summary: Optional[str] = None,
        test_summary: Optional[str] = None,
        test_verdict: str = "not_run",
        audit_verdict: str = "not_run",
    ) -> bool:
        logger.error("Incident #%s FAILED: %s", incident_id, reason)
        client.patch_incident(
            incident_id,
            {
                "claim_token": claim_token,
                "status": "failed",
                "root_cause_summary": root_cause,
                "fix_summary": fix_summary,
                "changed_files": changed_files or [],
                "test_summary": test_summary,
                "test_verdict": test_verdict,
                "audit_verdict": audit_verdict,
                "verification_status": "failed",
                "failure_reason": truncate_failure_reason(reason),
            },
        )
        return False

    try:
        # 1. Fetch origin/main and create clean detached ephemeral worktree (Audit Correction #1)
        fetch_ok, fetch_err = _fetch_origin_main(
            repo_root,
            timeout=DEFAULT_GIT_FETCH_TIMEOUT_SECONDS,
            max_attempts=2,
        )
        if not fetch_ok:
            return _fail_incident(fetch_err)

        wt_proc = _create_worktree(repo_root, worktree_dir, ref="origin/main")
        if wt_proc.returncode != 0:
            return _fail_incident(
                f"git worktree add failed (exit {wt_proc.returncode}): "
                f"{(wt_proc.stderr or wt_proc.stdout).strip()}"
            )
        worktree_created = True

        # 2. Run codex exec inside isolated worktree with stdin prompt (Audit Correction #7)
        codex_model = resolve_codex_model()
        schema_path = temp_root / "fix_schema.json"
        fix_out_path = temp_root / "fix_summary.json"
        schema_path.write_text(json.dumps(FIX_OUTPUT_SCHEMA, indent=2), encoding="utf-8")

        repair_prompt = _build_repair_prompt(claim_payload)
        codex_proc = _run_subprocess(
            build_codex_exec_command(
                codex_bin,
                worktree_dir=worktree_dir,
                schema_path=schema_path,
                fix_out_path=fix_out_path,
                codex_model=codex_model,
            ),
            cwd=worktree_dir,
            timeout=DEFAULT_CODEX_TIMEOUT_SECONDS,
            input_text=repair_prompt,
        )
        if codex_proc.returncode != 0:
            return _fail_incident(
                f"codex exec exited with code {codex_proc.returncode}: "
                f"{(codex_proc.stderr or codex_proc.stdout)[-800:]}"
            )

        fix_meta: Dict[str, Any] = {}
        if fix_out_path.exists():
            try:
                fix_meta = json.loads(fix_out_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                fix_meta = {}
        root_cause = str(fix_meta.get("root_cause_summary") or "").strip() or None
        fix_summary = str(fix_meta.get("fix_summary") or "").strip() or None
        commit_title = str(fix_meta.get("commit_title") or f"resolve {incident.get('stage')} error").strip()
        tests_from_codex = [
            normalize_repo_rel_path(t)
            for t in (fix_meta.get("tests_added_or_updated") or [])
            if isinstance(t, str) and t.strip()
        ]

        # 3. Validate strict backend-only path allowlist (Audit Correction #2)
        changed_files = _collect_worktree_changed_files(worktree_dir)
        allowed, allow_err = validate_watcher_changed_files(changed_files)
        if not allowed:
            return _fail_incident(
                f"Allowlist gate rejected diff: {allow_err}",
                changed_files=changed_files,
                root_cause=root_cause,
                fix_summary=fix_summary,
            )

        # 4. Run pytest + verify_living_docs inside isolated worktree
        pytest_targets: List[str] = []
        for candidate in tests_from_codex + [f for f in changed_files if f.startswith("tests/") and f.endswith(".py")]:
            if (worktree_dir / candidate).exists() and candidate not in pytest_targets:
                pytest_targets.append(candidate)
        for baseline in (
            "tests/test_simulation_closed_loop.py",
            "tests/test_simulation_checkpoints_phase2.py",
            "tests/test_simulation_harness_phase1.py",
        ):
            if (worktree_dir / baseline).exists() and baseline not in pytest_targets:
                pytest_targets.append(baseline)

        wt_env = dict(os.environ)
        wt_env["PYTHONPATH"] = str(worktree_dir)
        pytest_proc = _run_subprocess(
            [python_bin, "-m", "pytest", *pytest_targets, "-q"],
            cwd=worktree_dir,
            timeout=DEFAULT_TEST_TIMEOUT_SECONDS,
            env=wt_env,
        )
        test_output = (pytest_proc.stdout + "\n" + pytest_proc.stderr).strip()
        test_summary = test_output[-800:] if test_output else f"pytest exit={pytest_proc.returncode}"
        if pytest_proc.returncode != 0:
            return _fail_incident(
                f"pytest failed (exit {pytest_proc.returncode}): {test_summary}",
                changed_files=changed_files,
                root_cause=root_cause,
                fix_summary=fix_summary,
                test_summary=test_summary,
                test_verdict="failed",
            )

        for rel in changed_files:
            if rel.lower().endswith("readme.md"):
                docs_proc = _run_subprocess(
                    [python_bin, "scripts/verify_living_docs.py", "--path", rel],
                    cwd=worktree_dir,
                    timeout=60,
                    env=wt_env,
                )
                if docs_proc.returncode != 0:
                    return _fail_incident(
                        f"verify_living_docs.py failed on {rel}: {docs_proc.stdout[-400:]}",
                        changed_files=changed_files,
                        root_cause=root_cause,
                        fix_summary=fix_summary,
                        test_summary=test_summary,
                        test_verdict="passed",
                    )

        # 5. Independent audit gate via codex exec review --uncommitted (stdin prompt)
        audit_out_path = temp_root / "audit_report.txt"
        review_prompt = _build_audit_prompt(incident, changed_files)
        review_proc = _run_subprocess(
            build_codex_review_command(
                codex_bin,
                audit_out_path=audit_out_path,
                codex_model=codex_model,
            ),
            cwd=worktree_dir,
            timeout=DEFAULT_CODEX_TIMEOUT_SECONDS,
            input_text=review_prompt,
        )
        audit_text = (
            audit_out_path.read_text(encoding="utf-8", errors="replace")
            if audit_out_path.exists()
            else review_proc.stdout
        )
        verdict = parse_audit_verdict(audit_text)
        if review_proc.returncode != 0 or verdict not in {"PASS", "PASS WITH FINDINGS"}:
            return _fail_incident(
                f"Independent audit gate failed (exit={review_proc.returncode}, verdict={verdict}): "
                f"{audit_text[-600:]}",
                changed_files=changed_files,
                root_cause=root_cause,
                fix_summary=fix_summary,
                test_summary=test_summary,
                test_verdict="passed",
                audit_verdict=verdict or "FAIL",
            )

        if dry_run:
            logger.info("DRY-RUN: All gates passed for incident #%s; skipping push & deploy.", incident_id)
            return _fail_incident(
                "Dry-run mode enabled; verified locally without pushing or deploying.",
                changed_files=changed_files,
                root_cause=root_cause,
                fix_summary=fix_summary,
                test_summary=test_summary,
                test_verdict="passed",
                audit_verdict=verdict,
            )

        # 6. Allowlist-only commit & fail-closed push HEAD:refs/heads/main
        add_proc = _run_subprocess(["git", "add", "--", *changed_files], cwd=worktree_dir, timeout=30)
        if add_proc.returncode != 0:
            return _fail_incident(
                f"git add failed: {add_proc.stderr.strip()}",
                changed_files=changed_files,
                root_cause=root_cause,
                fix_summary=fix_summary,
                test_summary=test_summary,
                test_verdict="passed",
                audit_verdict=verdict,
            )

        safe_title = re.sub(r"[\r\n]+", " ", commit_title)[:72]
        commit_msg = f"fix(sim-closed-loop): {safe_title} [incident #{incident_id}]"
        commit_proc = _run_subprocess(
            ["git", "commit", "-m", commit_msg],
            cwd=worktree_dir,
            timeout=60,
        )
        if commit_proc.returncode != 0:
            return _fail_incident(
                f"git commit failed: {commit_proc.stderr.strip()}",
                changed_files=changed_files,
                root_cause=root_cause,
                fix_summary=fix_summary,
                test_summary=test_summary,
                test_verdict="passed",
                audit_verdict=verdict,
            )

        rev_proc = _run_subprocess(["git", "rev-parse", "HEAD"], cwd=worktree_dir, timeout=15)
        commit_hash = rev_proc.stdout.strip()[:64] if rev_proc.returncode == 0 else None

        push_proc = _run_subprocess(
            ["git", "push", "origin", "HEAD:refs/heads/main"],
            cwd=worktree_dir,
            timeout=120,
        )
        if push_proc.returncode != 0:
            return _fail_incident(
                f"git push origin HEAD:refs/heads/main failed (origin/main may have diverged): "
                f"{push_proc.stderr.strip()}",
                changed_files=changed_files,
                root_cause=root_cause,
                fix_summary=fix_summary,
                test_summary=test_summary,
                test_verdict="passed",
                audit_verdict=verdict,
            )

        # 7. Deploy to Oracle without alembic upgrade head (Audit Correction #3)
        deploy_ok, deploy_err = validate_deploy_command(deploy_cmd)
        if not deploy_ok:
            return _fail_incident(
                deploy_err,
                changed_files=changed_files,
                root_cause=root_cause,
                fix_summary=fix_summary,
                test_summary=test_summary,
                test_verdict="passed",
                audit_verdict=verdict,
            )

        deploy_args = shlex.split(deploy_cmd, posix=(os.name != "nt"))
        deploy_proc = _run_subprocess(
            deploy_args,
            cwd=worktree_dir,
            timeout=DEFAULT_DEPLOY_TIMEOUT_SECONDS,
        )
        if deploy_proc.returncode != 0:
            return _fail_incident(
                f"Oracle deploy failed (exit {deploy_proc.returncode}): "
                f"{(deploy_proc.stderr or deploy_proc.stdout)[-600:]}",
                changed_files=changed_files,
                root_cause=root_cause,
                fix_summary=fix_summary,
                test_summary=test_summary,
                test_verdict="passed",
                audit_verdict=verdict,
            )

        # 8. Verify BOTH GET /ready (200) AND POST /watcher/heartbeat (200) (Audit Correction #3)
        health_ok, health_detail = _verify_oracle_health(client, watcher_id=watcher_id)
        if not health_ok:
            return _fail_incident(
                health_detail,
                changed_files=changed_files,
                root_cause=root_cause,
                fix_summary=fix_summary,
                test_summary=test_summary,
                test_verdict="passed",
                audit_verdict=verdict,
            )

        # 9. Mark incident fixed + verified, then call rewind-and-resume
        patch_code, _, patch_raw = client.patch_incident(
            incident_id,
            {
                "claim_token": claim_token,
                "status": "fixed",
                "root_cause_summary": root_cause,
                "fix_summary": fix_summary,
                "commit_hash": commit_hash,
                "changed_files": changed_files,
                "test_summary": test_summary,
                "test_verdict": "passed",
                "audit_verdict": verdict,
                "verification_status": "verified",
            },
        )
        if patch_code != 200:
            logger.error("Failed to mark incident #%s fixed: HTTP %s %s", incident_id, patch_code, patch_raw)
            return False

        resume_code, _, resume_raw = client.rewind_and_resume(incident_id, claim_token)
        if resume_code != 200:
            logger.error(
                "Incident #%s fixed, but rewind-and-resume returned HTTP %s: %s",
                incident_id,
                resume_code,
                resume_raw[:300],
            )
            return False

        logger.info(
            "Incident #%s FIXED, VERIFIED, DEPLOYED, and RESUMED (commit=%s)",
            incident_id,
            commit_hash,
        )
        return True

    except Exception as exc:
        return _fail_incident(f"Unhandled watcher exception: {type(exc).__name__}: {exc}")
    finally:
        heartbeat.set_active_incident(None, None)
        if worktree_created:
            try:
                _remove_worktree(repo_root, worktree_dir)
            except Exception as cleanup_exc:
                logger.warning("Failed removing ephemeral worktree %s: %s", worktree_dir, cleanup_exc)
        shutil.rmtree(temp_root, ignore_errors=True)


def check_environment(*, dry_run: bool) -> Tuple[bool, List[str]]:
    """Fail-closed startup environment verification."""
    errors: List[str] = []
    codex_bin = resolve_codex_binary()
    if not codex_bin:
        errors.append("codex.cmd / codex binary not found on PATH.")
    else:
        proc = _run_subprocess([codex_bin, "--version"], cwd=REPO_ROOT, timeout=20)
        if proc.returncode != 0:
            errors.append(f"codex --version failed (exit {proc.returncode}).")
        else:
            logger.info("Detected Codex CLI: %s (%s)", codex_bin, proc.stdout.strip())

    token = (os.environ.get("SIMULATION_WATCHER_TOKEN") or "").strip()
    if not token:
        errors.append("SIMULATION_WATCHER_TOKEN environment variable is required.")

    deploy_cmd = (os.environ.get("ORACLE_DEPLOY_CMD") or "").strip()
    if not dry_run:
        ok, err = validate_deploy_command(deploy_cmd)
        if not ok:
            errors.append(err)
    elif deploy_cmd:
        ok, err = validate_deploy_command(deploy_cmd)
        if not ok:
            errors.append(err)

    return len(errors) == 0, errors


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local fail-closed watcher for Autonomous Closed-Loop Simulation Repair."
    )
    parser.add_argument(
        "--check-env",
        action="store_true",
        help="Validate Codex CLI, env vars, and deploy command safety, then exit.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Send one heartbeat, process at most one claimed incident, then exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run repair/tests/audit in isolated worktree without pushing or deploying.",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=DEFAULT_POLL_SECONDS,
        help="Incident poll interval in seconds (default 10).",
    )
    args = parser.parse_args(argv)

    ok, errors = check_environment(dry_run=args.dry_run)
    if not ok:
        for err in errors:
            logger.error("PREFLIGHT FAIL: %s", err)
        return 1

    if args.check_env:
        logger.info("PREFLIGHT PASS: Environment is ready.")
        return 0

    base_url = (os.environ.get("SIMULATION_BASE_URL") or DEFAULT_BASE_URL).strip()
    watcher_token = os.environ["SIMULATION_WATCHER_TOKEN"].strip()
    deploy_cmd = (os.environ.get("ORACLE_DEPLOY_CMD") or "").strip()
    codex_bin = resolve_codex_binary()
    assert codex_bin is not None
    python_bin = resolve_python_binary(REPO_ROOT)
    watcher_id = f"win-{socket.gethostname()}-{os.getpid()}"[:64]

    client = SimulationApiClient(base_url=base_url, watcher_token=watcher_token)
    heartbeat = HeartbeatLoop(client=client, watcher_id=watcher_id)
    heartbeat.start()
    logger.info("Watcher started: watcher_id=%s target=%s dry_run=%s", watcher_id, base_url, args.dry_run)

    try:
        while True:
            code, claim_payload, raw = client.claim_next_incident(watcher_id=watcher_id)
            if code == 200 and isinstance(claim_payload, dict) and claim_payload.get("incident"):
                process_claimed_incident(
                    client=client,
                    heartbeat=heartbeat,
                    claim_payload=claim_payload,
                    watcher_id=watcher_id,
                    codex_bin=codex_bin,
                    python_bin=python_bin,
                    deploy_cmd=deploy_cmd,
                    dry_run=args.dry_run,
                )
            elif code == 204:
                pass
            else:
                logger.warning("claim-next returned HTTP %s: %s", code, raw[:200])

            if args.once:
                break
            time.sleep(max(2.0, float(args.poll_seconds)))
    except KeyboardInterrupt:
        logger.info("Watcher interrupted; shutting down cleanly.")
    finally:
        heartbeat.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
