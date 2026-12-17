# One AGAR session per agent pane

Problem: pi, Claude Code and Codex read one static `Authorization` header for the AGAR MCP server, so every pane of an agent is one AGAR principal. Fix: `herdr-eng agar-session` attaches a session per pane (`POST /mcp/attach`, agar#334), passes it to the harness through the environment, renews the lease and revokes it on exit. Design source: AGAR `docs/specs/2026-12-08-agent-session-identity-design.md`.

| Harness | How the per-pane token arrives | Fallback when no wrapper ran |
|---|---|---|
| Claude Code | `headers.Authorization = "Bearer ${AGAR_SESSION_TOKEN:-<parent>}"` (env expansion in `headers`) | the parent token after `:-` |
| pi | `headers.Authorization = "!echo \"Bearer ${AGAR_SESSION_TOKEN:-<parent>}\""` (whole-value `!command`; pi's `${VAR}` has no default) | the parent token after `:-` |
| Codex | wrapper adds `-c mcp_servers.agar.env_http_headers={Authorization="AGAR_AUTHORIZATION"}`; Codex applies it over `http_headers` when the variable is set | `http_headers` as before |

Roll out (all opt-in, nothing else changes):

1. `herdr-eng agar-session enable` (dry run), then `--write`: rewrites the pi and claude AGAR entries; keeps `*.bak-agar-sessions`. Skip for Codex.
2. `herdr-eng agar-session shims ~/.local/share/herdr-engineering/agar-shims`, then put that directory first on PATH. New panes only; running harnesses keep their token until restarted.
3. Turn off for one command with `AGAR_SESSIONS=0`; remove the directory from PATH to turn off everywhere.

Behaviour: attaches only inside a herdr pane (`HERDR_PANE_ID`) and never when `AGAR_SESSION_TOKEN` is already set; label `herdr-<pane id>`; lease 12 h, renewed every 15 min; revoked on exit (a killed wrapper's session expires by itself). If the machine sleeps past the lease the harness gets 401 until restarted. The waker's own attach path is untouched. `herdr-eng agar-badge` already prefers the pane's `AGAR_SESSION_TOKEN`, so the badge shows `herdr-<pane>` per pane.
