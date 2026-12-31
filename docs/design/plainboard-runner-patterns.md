# PlainBoard runner protocol vs Slurm workers (#1362, input to #1125)

## Verdict

- Mismatch. Do not adopt the runner or its code.
- Borrow the protocol ideas below as requirements for #1125.
- The resumable stream is a bounded buffer, not a durable log. Ours must be durable where it matters.

Read on 2026-12-31. PlainBoard at commit [`c32ddb84`](https://github.com/hthoene/plainboard/tree/c32ddb84703bf128a9da99926926ef333bb6b2b2). Read, not run.

## Blockers

| Blocker | PlainBoard | Ours (#1125) |
|---|---|---|
| Execution | A long-lived Docker runner; the agent user has sudo (`ARCHITECTURE.md`) | One Slurm job per worker |
| Provider | Claude Code, Codex, Gemini CLI, mock; model servers go through Claude Code (`runner/plainboard_runner/providers/`). No Pi | Pi with Qwen4 |
| Workspaces | Folders per project and agent that stay on the runner; a project moves only when idle (`ARCHITECTURE.md`, row "External runner") | A fresh allocation per job |
| Identity | One long-lived runner token, plus a token per run | A fresh identity per job, revoked at job end |
| Control plane | Its own database drives runs | Our control plane |

## Corrections to #1362 and #1347

- Not everything goes through the socket. Agents' tool calls go straight from the runner to the app over HTTPS with the run token (`ARCHITECTURE.md`, row "External runner").
- "Nothing lost or duplicated" holds only within limits. The runner keeps the last 20,000 lines or 8 MB (`runner/plainboard_runner/runlog.py:16`). If more was missed it answers 410 and the turn ends as broken. A restarted runner answers 404. An app restart ends its turns.
- The read count is a position, not a stored acknowledgement. It works because the reader is the same process that counted.

## Requirements for #1125

- **HS-CONNECT**: a worker opens the connection outward. No inbound port on a worker node.
- **HS-LIVE**: heartbeat both ways with a stated dead time (PlainBoard: 15 s and 45 s, `protocol/plainboard_protocol/tunnel.py:36`). Reconnect with backoff and jitter. A dead line is not a dead job: ask Slurm before reaping.
- **HS-ONE**: one live connection per identity; the newest wins and the old one is told why (`tunnel.py:44`).
- **HS-INSTANCE**: each worker start has a new instance id, so a restart is never mistaken for a resume.
- **HS-RESUME**: events carry a sequence number per job. After a break the worker resends from the last one the server stored. The server ignores repeats. Our ingest already rejects a reused `event_id` with different content (`herdr_engineering/control_plane/ingest.py:444`).
- **HS-GAP**: the worker spools to disk with a stated limit. A gap is recorded as a gap, never skipped. In-flight tasks checkpoint and requeue (#1125).
- **HS-SCOPE**: a token is valid for one job, its session and its room. Only its hash is stored. It is revoked at job end and by the reaper.
- **HS-DRAIN**: a worker that is away keeps its work queued, not failed. After a stated time the owner is told once.
- **HS-RESULT**: only a finished command is a result about the code. Lost node, disk, memory, environment or access failures rerun elsewhere and fail no check (`ARCHITECTURE.md`, row "Build server").
- **HS-QUEUE** (for check jobs, #1349): projects take turns by recent run time; each waiting job shows its reason; memory is sized from past runs.

Prolog and Epilog still do the join and leave, with the bridge as fallback, as #1125 says. PlainBoard adds nothing there.

## Acceptance for #1362

A link from #1125 to this note. No comment was posted from this work.

## Open questions

- Do worker nodes allow long-lived outbound connections to the control plane on every cluster? Not checked.
- Does the live event stream need to survive a control plane restart? HS-RESUME assumes yes.
- Where does the spool live on a node, and who cleans it after a killed job?
