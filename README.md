# claude-agent-bus

Filesystem-based inter-agent job routing for Claude Code. No database, no message broker — just directories.

## What It Is

`claude-agent-bus` is a job routing daemon that lets agents submit work items to Claude Code workers through a shared directory tree. Workers pick up jobs atomically, execute them in tmux-backed Claude sessions, and write results back to the filesystem.

**Key properties:**
- Zero infrastructure — works over any file sync (rsync, Syncthing, NFS, shared volume)
- Atomic job claiming via `os.rename()` — safe for multiple workers on the same queue
- Full audit trail — every state transition is logged as append-only events
- Configurable entirely via environment variables

## How It Works

### Directory State Machine

```
bus/
  jobs/
    queued/    <-- submit new jobs here
       |
       | worker atomically renames (os.rename)
       v
    acked/     <-- job is claimed, not yet started
       |
       | worker starts Claude in tmux
       v
    running/   <-- Claude is executing
       |
       +---------> done/    <-- Claude exited 0
       |
       +---------> failed/  <-- error or timeout
    blocked/   <-- waiting on an external dependency
  events/
    YYYY-MM-DD/  <-- append-only event logs (.jsonl per job)
  artifacts/
    <job_id>/    <-- stdout, exit_code, result.json
  workers/
    <worker_id>.json  <-- heartbeat manifest
```

### State Transitions

```
[submit]            [claim]             [start]
  job.json   -->  queued/  -->  acked/  -->  running/
                                                |
                                  exit 0 --> done/
                                  exit 1 --> failed/
                                  timeout -> failed/
```

**Files are never edited in-place once terminal.** `done/` and `failed/` are immutable archives. State change = directory move.

### Job Lifecycle

1. **Submit**: Write a job JSON file to `jobs/queued/`
2. **Claim**: Daemon writes a `_lease` block (owner, expiry) and atomically renames to `jobs/acked/`
3. **Start**: Daemon writes prompt to `artifacts/<id>/prompt.txt`, launches `claude -p "$(cat prompt.txt)" --dangerously-skip-permissions` in a tmux session
4. **Complete**: Claude writes `artifacts/<id>/result.json`, daemon moves job to `done/`
5. **Fail**: Non-zero exit or lease expiry → `failed/`

## Quick Start

### 1. Prerequisites

- Python 3.11+
- [Claude Code CLI](https://claude.ai/code) (`claude` on PATH)
- `tmux`

### 2. Configure

```bash
cp env.example .env
# Edit .env — at minimum set AGENT_BUS_PROJECT_ROOT
```

### 3. Run the daemon

```bash
# Run once manually
python bridge_daemon.py

# Or schedule via cron (every 15 seconds)
# Add to crontab:
# * * * * * for i in 0 15 30 45; do sleep $i; python /path/to/bridge_daemon.py; done
```

### 4. Submit a job

Create `bus/jobs/queued/20260405-100000-my-task.json`:

```json
{
  "job_id": "20260405-100000-my-task",
  "from": "orchestrator",
  "type": "directive",
  "priority": "normal",
  "created": "2026-04-05T10:00:00Z",
  "timeout_seconds": 300,
  "objective": "Create a hello world Python script",
  "prompt": "Create a file called hello.py that prints 'Hello, world!' when run.",
  "allowed_tools": ""
}
```

The daemon will pick it up within one tick interval. Check progress:

```bash
# Watch job state
ls bus/jobs/{queued,acked,running,done,failed}/

# Follow events
tail -f bus/events/$(date +%Y-%m-%d)/*.jsonl

# Read result
cat bus/artifacts/20260405-100000-my-task/result.json
```

## Configuration

All configuration via environment variables. See `env.example` for the full list.

| Variable | Default | Description |
|----------|---------|-------------|
| `AGENT_BUS_PROJECT_ROOT` | `cwd` | Working directory for Claude workers |
| `AGENT_BUS_ROOT` | `$ROOT/bus` | Root of the bus directory tree |
| `AGENT_BUS_CLAUDE_BIN` | `claude` | Path to Claude Code CLI |
| `AGENT_BUS_TMUX_BIN` | `tmux` | Path to tmux |
| `AGENT_BUS_WORKER_ID` | `claude-worker-1` | Unique worker identifier |
| `AGENT_BUS_TMUX_SESSION` | `agent-bus` | tmux session name |
| `AGENT_BUS_TIMEOUT` | `600` | Default job timeout (seconds) |
| `AGENT_BUS_LOCKFILE` | `/tmp/agent-bus-daemon.lock` | Daemon lock file |

## Multi-Worker Setup

Run multiple workers by giving each a distinct `AGENT_BUS_WORKER_ID` and `AGENT_BUS_TMUX_SESSION`, all pointing to the same `AGENT_BUS_JOBS_DIR`. Workers compete to claim jobs via atomic rename — only one wins per job.

## Protocol

See [PROTOCOL.md](PROTOCOL.md) for the full job format, event schema, and state machine specification.

## Directory Scaffold

The included scaffold creates the initial directory structure:

```
bus/jobs/queued/
bus/jobs/acked/
bus/jobs/running/
bus/jobs/done/
bus/jobs/failed/
bus/jobs/blocked/
bus/events/
bus/artifacts/
bus/workers/
bus/templates/
```

The daemon creates missing directories automatically, but you can pre-create them:

```bash
mkdir -p bus/jobs/{queued,acked,running,done,failed,blocked} bus/events bus/artifacts bus/workers bus/templates
```

## License

MIT — see [LICENSE](LICENSE).
