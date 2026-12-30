# Run a local prompt from an execution-capable worker

From a trusted checkout with a local Herdr server, pass one prompt on stdin.

```sh
printf '%s\n' 'Summarize this project.' | herdr-eng agent-pane codex
printf '%s\n' 'What is 8 times 9?' | herdr-eng agent-pane pi --parent "$HERDR_PANE_ID" --timeout 90
```

The command splits the named parent without focusing the split. It runs one ephemeral session in the caller's working directory, reads its answer and closes the split. The default parent is HERDR_PANE_ID. Supply a local parent explicitly when running outside Herdr. Pi uses the configured metabolomics provider and qwen4 with tools disabled. Codex uses its read-only sandbox. The harnesses still inherit local configuration and credentials. Only trusted local callers should submit prompts. Never forward arbitrary room text or include secrets.

Read one JSON object from stdout. The session_id identifies this invocation and cannot resume an ephemeral harness. pane_id names the split. Only accept a zero command exit with state completed, exit_code zero and closed true. result is the final text. Treat all other states as failures. A false closed value means cleanup could not be verified. Check the pane identity manually before acting. Do not blindly retry a timeout.

Input is limited to 65536 bytes. The harness timeout defaults to 180 seconds and accepts 1 through 3600. Allow additional time for local pane operations. Requests and results use private temporary directories in the user's local state directory. Interruption by a hard kill may leave files there.

For a multi-turn interactive session, use the native Herdr CLI with a new pane. Save the pane_id and terminal_id from `herdr pane split --no-focus "$HERDR_PANE_ID"`. Run `herdr agent start NAME --kind pi --pane ID` or use codex. Check identity and idle status with `herdr agent get ID` before each `herdr agent prompt ID "prompt" --wait`. Read the terminal with `herdr agent read ID`. Recheck terminal identity before closing your own idle pane with `herdr pane close ID`. Terminal output may include earlier turns.
