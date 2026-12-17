#!/bin/bash
# Stand-in for the pi binary, used by the pi-rollout integration tests inside a REAL herdr pane (not a herdr fake).
# Started as `exec -a pi bash pi_standin.sh --session <id>` so the process argv0 is "pi", like real pi.
# It reports to the real herdr through the CLI (the pane's HERDR_SOCKET_PATH/HERDR_PANE_ID are injected by herdr):
# report-agent (+ session id) and report-metadata token pi_eng_rev, as the herdr pi integration and pi-engineering do.
# $PI_STANDIN_CONTROL lists one line per start: "<rev|-> <session-to-report|-> <idle|working> <start-delay-s> <quit-delay-s>".
# Optional 6th field "<hint-id|->": the id printed in the /quit resume hint instead of the reported one (pi prints the
# id in the session file's header, which can differ from the file-name uuid herdr reports).
# The hint is printed in real pi's format: ONE line `To resume this session: pi --session <id>` (pi-coding-agent
# interactive-mode.js). Optional 7th field "wrap" prints it soft-wrapped over two rows, as a narrow pane shows it.
# Each start consumes the first line (the last repeats). $PI_STANDIN_LOG gets "<pid> <resumed-session> <rev>".
session=fresh-session
[ "$1" = "--session" ] && session="$2"
line=$(head -n 1 "$PI_STANDIN_CONTROL")
if [ "$(wc -l < "$PI_STANDIN_CONTROL")" -gt 1 ]; then tail -n +2 "$PI_STANDIN_CONTROL" > "$PI_STANDIN_CONTROL.tmp" && mv "$PI_STANDIN_CONTROL.tmp" "$PI_STANDIN_CONTROL"; fi
read -r rev reported state delay qdelay hintid wrap <<< "$line"
[ "$reported" = "-" ] && reported="$session"
echo "$$ $session $rev" >> "$PI_STANDIN_LOG"
# Real pi needs seconds to boot. Observed with herdr 0.9.5: a token reported in the first ~second after the process
# appears is lost (herdr's own agent detection resets the pane's agent afterwards), so report only after a boot delay.
sleep $((2 + ${delay:-0}))
herdr pane report-agent "$HERDR_PANE_ID" --source standin --agent pi --state "${state:-idle}" --agent-session-id "$reported" >/dev/null
herdr pane report-agent-session "$HERDR_PANE_ID" --source standin --agent pi --agent-session-id "$reported" >/dev/null
[ "$rev" != "-" ] && herdr pane report-metadata "$HERDR_PANE_ID" --source pi-engineering --agent pi --token "pi_eng_rev=$rev" >/dev/null
if [ "$state" = "working" ]; then   # herdr falls back to screen detection of a quiet pane, so keep reporting working
  ( while true; do herdr pane report-agent "$HERDR_PANE_ID" --source standin --agent pi --state working >/dev/null 2>&1; sleep 1; done ) &
  trap 'kill $! 2>/dev/null' EXIT
fi
while IFS= read -r l; do
  if [ "$l" = "/quit" ]; then
    sleep "${qdelay:-0}"
    herdr pane release-agent "$HERDR_PANE_ID" --source standin --agent pi >/dev/null
    [ -n "$hintid" ] && [ "$hintid" != "-" ] && reported="$hintid"
    if [ "$wrap" = "wrap" ]; then printf '\nTo resume this session:\npi --session %s\n' "$reported"
    else printf '\nTo resume this session: pi --session %s\n' "$reported"; fi
    exit 0
  fi
done
