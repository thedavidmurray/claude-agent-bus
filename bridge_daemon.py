#!/usr/bin/env python3
"""Agent bus daemon: routes structured jobs to Claude Code workers.

Runs on a periodic schedule (e.g. via cron or launchd). Watches the jobs/queued/
directory for new job JSON files, claims them atomically, executes via
tmux-backed Claude sessions, and writes results to artifacts/<job_id>/.

All state is filesystem-based -- designed to work over any file sync mechanism.

Configuration:
    All paths and settings are controlled by environment variables.
    See .env.example for the full list.
"""

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Config (override with environment variables)
# ---------------------------------------------------------------------------

# Base paths - override for your installation
PROJECT_ROOT = Path(os.environ.get("AGENT_BUS_PROJECT_ROOT", Path.cwd()))
BUS_ROOT = Path(os.environ.get("AGENT_BUS_ROOT", PROJECT_ROOT / "bus"))
JOBS_DIR = Path(os.environ.get("AGENT_BUS_JOBS_DIR", BUS_ROOT / "jobs"))
WORKERS_DIR = Path(os.environ.get("AGENT_BUS_WORKERS_DIR", BUS_ROOT / "workers"))
EVENTS_DIR = Path(os.environ.get("AGENT_BUS_EVENTS_DIR", BUS_ROOT / "events"))
ARTIFACTS_DIR = Path(os.environ.get("AGENT_BUS_ARTIFACTS_DIR", BUS_ROOT / "artifacts"))

# Binary paths - auto-detected from PATH if not specified
CLAUDE_BIN = os.environ.get("AGENT_BUS_CLAUDE_BIN", "claude")
TMUX_BIN = os.environ.get("AGENT_BUS_TMUX_BIN", "tmux")

# Worker configuration
WORKER_ID = os.environ.get("AGENT_BUS_WORKER_ID", "claude-worker-1")
TMUX_SESSION = os.environ.get("AGENT_BUS_TMUX_SESSION", "agent-bus")
LOCKFILE = Path(os.environ.get("AGENT_BUS_LOCKFILE", "/tmp/agent-bus-daemon.lock"))

# Timing configuration
DEFAULT_TIMEOUT = int(os.environ.get("AGENT_BUS_TIMEOUT", "600"))  # 10 minutes
MAX_PROMPT_FILE_AGE = int(os.environ.get("AGENT_BUS_MAX_PROMPT_AGE", "3600"))  # 1h

VERSION = "0.2.0"


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def log(msg: str) -> None:
    print(f"[{now_iso()}] {msg}", flush=True)


def load_job(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def save_job(path: Path, job: dict) -> None:
    path.write_text(json.dumps(job, indent=2, default=str) + "\n", encoding="utf-8")


def emit_event(job_id: str, event: str, detail: str, **extra) -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    day_dir = EVENTS_DIR / today
    day_dir.mkdir(parents=True, exist_ok=True)
    entry = {"ts": now_iso(), "job_id": job_id, "event": event, "detail": detail}
    entry.update(extra)
    with open(day_dir / f"{job_id}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, default=str) + "\n")


# ---------------------------------------------------------------------------
# Lock
# ---------------------------------------------------------------------------


def acquire_lock() -> bool:
    if LOCKFILE.exists():
        try:
            pid = int(LOCKFILE.read_text().strip())
            os.kill(pid, 0)  # check if alive
            return False  # another instance running
        except (ValueError, ProcessLookupError, PermissionError):
            LOCKFILE.unlink(missing_ok=True)  # stale lock
    LOCKFILE.write_text(str(os.getpid()))
    return True


def release_lock() -> None:
    LOCKFILE.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# tmux helpers
# ---------------------------------------------------------------------------


def tmux_session_exists() -> bool:
    r = subprocess.run(
        [TMUX_BIN, "has-session", "-t", TMUX_SESSION],
        capture_output=True,
    )
    return r.returncode == 0


def ensure_tmux() -> bool:
    if tmux_session_exists():
        return True
    r = subprocess.run(
        [TMUX_BIN, "new-session", "-d", "-s", TMUX_SESSION, "-x", "200", "-y", "50"],
        capture_output=True,
    )
    if r.returncode != 0:
        log(f"Failed to create tmux session: {r.stderr.decode()}")
        return False
    log(f"Created tmux session: {TMUX_SESSION}")
    return True


def tmux_pane_busy() -> bool:
    """Check if the tmux pane is running a command (not at shell prompt)."""
    r = subprocess.run(
        [TMUX_BIN, "list-panes", "-t", TMUX_SESSION, "-F", "#{pane_current_command}"],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return False
    cmd = r.stdout.strip()
    # If it's a shell, the pane is idle
    return cmd not in ("zsh", "bash", "sh", "fish", "")


def tmux_send(command: str) -> None:
    subprocess.run(
        [TMUX_BIN, "send-keys", "-t", TMUX_SESSION, command, "Enter"],
        capture_output=True,
    )


# ---------------------------------------------------------------------------
# Worker manifest
# ---------------------------------------------------------------------------


def write_manifest(state: str = "idle", current_job: str | None = None) -> None:
    WORKERS_DIR.mkdir(parents=True, exist_ok=True)
    import socket

    manifest = {
        "worker_id": WORKER_ID,
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "tmux_session": TMUX_SESSION,
        "state": state,
        "last_heartbeat": now_iso(),
        "current_job": current_job,
        "max_concurrent": 1,
        "version": VERSION,
    }
    path = WORKERS_DIR / f"{WORKER_ID}.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Job state machine
# ---------------------------------------------------------------------------


def is_terminal(job_name: str) -> bool:
    """Check if a job already exists in a terminal state (done/failed)."""
    return (JOBS_DIR / "done" / job_name).exists() or (JOBS_DIR / "failed" / job_name).exists()


def scan_queued() -> list[Path]:
    queued_dir = JOBS_DIR / "queued"
    if not queued_dir.exists():
        return []
    jobs = []
    for p in sorted(queued_dir.glob("*.json")):
        if is_terminal(p.name):
            # Stale job re-synced from remote -- remove it
            p.unlink()
            log(f"Removed stale queued job (already terminal): {p.name}")
        else:
            jobs.append(p)
    return jobs


def claim_job(queued_path: Path) -> Path | None:
    """Atomically move job from queued/ to acked/. Returns new path or None."""
    acked_dir = JOBS_DIR / "acked"
    acked_dir.mkdir(parents=True, exist_ok=True)
    dest = acked_dir / queued_path.name

    # Write lease into job before moving
    job = load_job(queued_path)
    timeout = job.get("timeout_seconds", DEFAULT_TIMEOUT)
    acquired = now_iso()
    job["_lease"] = {
        "owner": WORKER_ID,
        "acquired_at": acquired,
        "expires_at": datetime.fromtimestamp(
            now_ts() + timeout, tz=timezone.utc
        )
        .replace(microsecond=0)
        .isoformat(),
        "last_progress_at": acquired,
    }
    save_job(queued_path, job)

    try:
        os.rename(str(queued_path), str(dest))
    except FileNotFoundError:
        log(f"Job already claimed by another worker: {queued_path.name}")
        return None

    job_id = job.get("job_id", queued_path.stem)
    emit_event(job_id, "acked", f"claimed by {WORKER_ID}", owner=WORKER_ID)
    log(f"Claimed job: {job_id}")
    return dest


def start_job(acked_path: Path) -> Path | None:
    """Move job from acked/ to running/ and spawn Claude in tmux."""
    job = load_job(acked_path)
    job_id = job.get("job_id", acked_path.stem)

    # Ensure artifacts dir
    art_dir = ARTIFACTS_DIR / job_id
    art_dir.mkdir(parents=True, exist_ok=True)

    # Build prompt
    objective = job.get("objective", "")
    prompt_text = job.get("prompt", "")
    from_agent = job.get("from", "unknown")

    full_prompt = f"""You are a worker agent executing job {job_id} from {from_agent}.
Working directory: {PROJECT_ROOT}

OBJECTIVE: {objective}

INSTRUCTIONS:
{prompt_text}

When complete, write a JSON file to {art_dir}/result.json with:
{{"status": "success", "summary": "<what you did>", "artifacts": ["<list of files created/modified>"]}}

If you encounter a blocking error, write:
{{"status": "failed", "summary": "<what went wrong>", "error": "<details>"}}
"""

    # Write prompt to temp file (avoids shell quoting hell)
    prompt_file = art_dir / "prompt.txt"
    prompt_file.write_text(full_prompt, encoding="utf-8")

    # Build Claude command
    stdout_file = art_dir / "stdout.txt"
    exit_code_file = art_dir / "exit_code"

    # Allowed tools from job spec, or default to broad set
    allowed = job.get("allowed_tools", "")

    claude_cmd = f'{CLAUDE_BIN} -p "$(cat {prompt_file})" --dangerously-skip-permissions'
    if allowed:
        claude_cmd += f' --allowedTools "{allowed}"'
    claude_cmd += f" > {stdout_file} 2>&1; echo $? > {exit_code_file}"

    # Ensure tmux is ready
    if not ensure_tmux():
        log(f"Cannot start job {job_id}: tmux unavailable")
        move_to_failed(acked_path, job, "tmux session unavailable")
        return None

    # Check pane is idle
    if tmux_pane_busy():
        log(f"tmux pane busy, deferring job {job_id}")
        return None  # leave in acked, try next tick

    # Move to running/
    running_dir = JOBS_DIR / "running"
    running_dir.mkdir(parents=True, exist_ok=True)
    dest = running_dir / acked_path.name
    os.rename(str(acked_path), str(dest))

    # Spawn Claude
    tmux_send(claude_cmd)
    emit_event(job_id, "running", f"spawned in tmux {TMUX_SESSION}")
    log(f"Started job: {job_id}")

    write_manifest(state="busy", current_job=job_id)
    return dest


def check_running() -> None:
    """Poll all running jobs. Finalize or timeout as needed."""
    running_dir = JOBS_DIR / "running"
    if not running_dir.exists():
        return

    for job_path in running_dir.glob("*.json"):
        job = load_job(job_path)
        job_id = job.get("job_id", job_path.stem)
        art_dir = ARTIFACTS_DIR / job_id
        exit_code_file = art_dir / "exit_code"

        # Check if Claude finished
        if exit_code_file.exists():
            code_str = exit_code_file.read_text().strip()
            try:
                code = int(code_str)
            except ValueError:
                code = 1

            result_file = art_dir / "result.json"
            if code == 0:
                # Success -- generate result.json from stdout if Claude didn't
                if not result_file.exists():
                    stdout_file = art_dir / "stdout.txt"
                    stdout_text = stdout_file.read_text(encoding="utf-8")[:2000] if stdout_file.exists() else ""
                    fallback = {
                        "status": "success",
                        "summary": stdout_text[:500] if stdout_text else "Completed with no output",
                        "artifacts": [],
                        "note": "result.json auto-generated by agent bus daemon",
                    }
                    result_file.write_text(json.dumps(fallback, indent=2) + "\n", encoding="utf-8")
                move_to_done(job_path, job)
            else:
                stdout_file = art_dir / "stdout.txt"
                stdout_text = stdout_file.read_text(encoding="utf-8")[:500] if stdout_file.exists() else ""
                move_to_failed(job_path, job, f"exit code {code}: {stdout_text[:200]}")
            continue

        # Check lease expiry
        lease = job.get("_lease", {})
        expires = lease.get("expires_at")
        if expires:
            from datetime import datetime as dt

            try:
                exp_dt = dt.fromisoformat(expires)
                if datetime.now(timezone.utc) > exp_dt:
                    log(f"Job {job_id} lease expired, killing")
                    # Kill the tmux pane content (send Ctrl-C)
                    subprocess.run(
                        [TMUX_BIN, "send-keys", "-t", TMUX_SESSION, "C-c", ""],
                        capture_output=True,
                    )
                    move_to_failed(job_path, job, "lease expired (timeout)")
                    continue
            except (ValueError, TypeError):
                pass

        # Update heartbeat
        lease["last_progress_at"] = now_iso()
        job["_lease"] = lease
        save_job(job_path, job)
        emit_event(job_id, "progress", "worker alive, claude running")


def move_to_done(job_path: Path, job: dict) -> None:
    job_id = job.get("job_id", job_path.stem)
    done_dir = JOBS_DIR / "done"
    done_dir.mkdir(parents=True, exist_ok=True)
    dest = done_dir / job_path.name

    # Calculate duration
    lease = job.get("_lease", {})
    acquired = lease.get("acquired_at", "")
    duration = None
    if acquired:
        try:
            start = datetime.fromisoformat(acquired)
            duration = int((datetime.now(timezone.utc) - start).total_seconds())
        except (ValueError, TypeError):
            pass

    os.rename(str(job_path), str(dest))
    emit_event(job_id, "done", "completed successfully", duration_s=duration)
    log(f"Job done: {job_id} (duration: {duration}s)")
    write_manifest(state="idle")


def move_to_failed(job_path: Path, job: dict, reason: str) -> None:
    job_id = job.get("job_id", job_path.stem)
    failed_dir = JOBS_DIR / "failed"
    failed_dir.mkdir(parents=True, exist_ok=True)
    dest = failed_dir / job_path.name
    os.rename(str(job_path), str(dest))
    emit_event(job_id, "failed", reason)
    log(f"Job failed: {job_id} -- {reason}")
    write_manifest(state="idle")


# ---------------------------------------------------------------------------
# Main tick
# ---------------------------------------------------------------------------


def tick() -> None:
    """Single daemon tick: scan, claim, start, check."""
    # Check running jobs first (highest priority)
    check_running()

    # If something is running, just heartbeat
    running_dir = JOBS_DIR / "running"
    if running_dir.exists() and list(running_dir.glob("*.json")):
        return  # busy, wait for completion

    # Check for acked jobs that haven't started (daemon restarted mid-claim)
    acked_dir = JOBS_DIR / "acked"
    if acked_dir.exists():
        for acked_path in sorted(acked_dir.glob("*.json")):
            result = start_job(acked_path)
            if result:
                return  # started one, wait for next tick

    # Scan for new queued jobs
    queued = scan_queued()
    if not queued:
        return

    # Claim the oldest job (FIFO by filename sort)
    claimed = claim_job(queued[0])
    if claimed:
        start_job(claimed)


def run_once() -> None:
    """Single invocation with lock management."""
    if not acquire_lock():
        return  # another instance running

    try:
        # Ensure directories exist
        for sub in ("queued", "acked", "running", "done", "failed"):
            (JOBS_DIR / sub).mkdir(parents=True, exist_ok=True)
        WORKERS_DIR.mkdir(parents=True, exist_ok=True)
        EVENTS_DIR.mkdir(parents=True, exist_ok=True)
        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)

        # Write manifest (heartbeat even if idle)
        running_dir = JOBS_DIR / "running"
        running_jobs = list(running_dir.glob("*.json")) if running_dir.exists() else []
        if running_jobs:
            job = load_job(running_jobs[0])
            write_manifest(state="busy", current_job=job.get("job_id"))
        else:
            write_manifest(state="idle")

        tick()

    except Exception as e:
        log(f"ERROR in tick: {e}")
        import traceback

        traceback.print_exc()
    finally:
        release_lock()


if __name__ == "__main__":
    run_once()
