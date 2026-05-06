---
title: Agent Bus Inter-Agent Communication Protocol
version: 1.1
created: 2026-04-04
---

# Inter-Agent Communication Protocol

## Transport

Files are the transport layer. Agents communicate by writing, moving, and reading JSON/Markdown files in a shared directory tree. This design works over any file sync mechanism (rsync, NFS, shared volume, Dropbox, etc.) and requires no running server.

## Directory Structure

```
bus/
  jobs/
    queued/       NEW jobs pending pickup by a worker
    acked/        Jobs claimed but not yet started
    running/      Jobs currently executing
    done/         Completed jobs (terminal, immutable)
    failed/       Failed jobs (terminal, immutable)
    blocked/      Jobs waiting on a dependency
  events/
    YYYY-MM-DD/   Append-only event log per job per day (.jsonl)
  artifacts/
    <job_id>/     Output files for each job
  workers/
    <worker_id>.json   Worker heartbeat + manifest
  templates/
    example-job.json   Example job format
```

### State Machine (Event Sourcing)

Files are **immutable events**. Directories represent **state transitions**.

```
queued/ --> acked/ --> running/ --> done/
                                \-> failed/
```

| State | Location | Meaning | Exit Transition |
|-------|----------|---------|-----------------|
| **Queued** | `jobs/queued/*.json` | Pending pickup | Claimed → acked/ |
| **Acked** | `jobs/acked/*.json` | Claimed, not started | Started → running/ |
| **Running** | `jobs/running/*.json` | Executing | Complete → done/ or failed/ |
| **Done** | `jobs/done/*.json` | Completed successfully | Terminal state |
| **Failed** | `jobs/failed/*.json` | Errored or timed out | Terminal state |
| **Blocked** | `jobs/blocked/*.json` | Waiting on dependency | Manually resolved → queued/ |

### State Transition Rules

1. **Files are never edited in-place once terminal** — done/ and failed/ are immutable archives
2. **State change = directory move** — atomic `os.rename()` prevents double-claiming
3. **Lease expiry** — running jobs have a `_lease.expires_at`; daemon moves expired jobs to failed/
4. **FIFO ordering** — jobs are claimed in filename sort order (use timestamp prefixes for priority)

### Transition Triggers

- **→ acked/**: Worker claims job (writes lease, renames file atomically)
- **→ running/**: Worker starts Claude process in tmux
- **→ done/**: Claude exits 0 AND writes `artifacts/<id>/result.json`
- **→ failed/**: Claude exits non-zero, lease expires, or worker writes failure
- **→ blocked/**: External agent determines a dependency must be resolved first

## Job Format

```json
{
  "job_id": "job-20260405-001",
  "from": "orchestrator",
  "to": "worker-1",
  "type": "directive",
  "priority": "normal",
  "created": "2026-04-05T10:00:00Z",
  "timeout_seconds": 600,
  "objective": "Short description of what should be accomplished",
  "prompt": "Full instructions for the Claude worker agent...",
  "allowed_tools": "",
  "context": {
    "related_files": [],
    "task_id": ""
  }
}
```

### Field Reference

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `job_id` | string | yes | Unique job identifier (use timestamp prefix for FIFO) |
| `from` | string | yes | Originating agent or system |
| `to` | string | no | Target worker (omit for any-worker routing) |
| `type` | string | yes | `directive`, `query`, `response` |
| `priority` | string | no | `normal`, `high`, `urgent` |
| `created` | ISO-8601 | yes | Job creation timestamp |
| `timeout_seconds` | int | no | Max execution time (default: 600) |
| `objective` | string | yes | One-line description of goal |
| `prompt` | string | yes | Full instructions for the worker agent |
| `allowed_tools` | string | no | Comma-separated tool allowlist (empty = all) |
| `context` | object | no | Arbitrary metadata for the worker |

## Lease Format (worker-written)

When a worker claims a job, it writes a `_lease` block before moving to acked/:

```json
{
  "_lease": {
    "owner": "worker-1",
    "acquired_at": "2026-04-05T10:00:05Z",
    "expires_at": "2026-04-05T10:10:05Z",
    "last_progress_at": "2026-04-05T10:00:05Z"
  }
}
```

## Result Format

Workers write `artifacts/<job_id>/result.json` on completion:

```json
{
  "status": "success",
  "summary": "Implemented feature X, created 3 files",
  "artifacts": ["src/feature_x.py", "tests/test_feature_x.py"]
}
```

On failure:

```json
{
  "status": "failed",
  "summary": "Could not complete due to missing dependency",
  "error": "FileNotFoundError: config.yaml not found"
}
```

## Worker Manifest

Workers write `workers/<worker_id>.json` as a heartbeat:

```json
{
  "worker_id": "worker-1",
  "hostname": "my-machine",
  "pid": 12345,
  "tmux_session": "agent-bus",
  "state": "idle",
  "last_heartbeat": "2026-04-05T10:00:00Z",
  "current_job": null,
  "max_concurrent": 1,
  "version": "0.2.0"
}
```

## Event Log Format

Events are appended to `events/YYYY-MM-DD/<job_id>.jsonl`:

```json
{"ts": "2026-04-05T10:00:05Z", "job_id": "job-001", "event": "acked", "detail": "claimed by worker-1", "owner": "worker-1"}
{"ts": "2026-04-05T10:00:06Z", "job_id": "job-001", "event": "running", "detail": "spawned in tmux agent-bus"}
{"ts": "2026-04-05T10:05:30Z", "job_id": "job-001", "event": "done", "detail": "completed successfully", "duration_s": 324}
```

## File Naming Conventions

- Jobs: `{YYYYMMDD-HHMMSS}-{short-description}.json` (sorts chronologically = FIFO)
- Events: per-day directories, one `.jsonl` per job
- Workers: `{worker_id}.json`
- Artifacts: `{job_id}/result.json`, `{job_id}/stdout.txt`, `{job_id}/exit_code`

## Adding a New Worker

1. Set `AGENT_BUS_WORKER_ID` to a unique ID
2. Set `AGENT_BUS_TMUX_SESSION` to a unique tmux session name
3. Run `bridge_daemon.py` on a cron/launchd schedule
4. The worker will self-register in `workers/` and begin processing queued jobs

## Sync / Multi-Machine Setup

The bus is sync-agnostic. If you want two machines to share a job queue:

1. Set up any file sync (rsync, Syncthing, NFS, etc.) between `bus/` directories
2. Workers on each machine will atomically claim jobs via `os.rename()` — safe across sync if your sync preserves atomicity on the target
3. Use distinct `AGENT_BUS_WORKER_ID` values per machine

**Note**: `os.rename()` is atomic on POSIX local filesystems. For network filesystems, test your sync tool's atomicity guarantees before relying on multi-worker claiming.
