### Add: native handoff history for the session map

- The opt-in local gateway setting `native_handoff_history` exposes a control-only history of controller outcomes. The route never returns prompts, paths, raw session IDs or error messages.
- The response covers up to 4,096 triggered chains in the last 8 MiB of the host log. Missing destinations remain unknown. Turnaround is the elapsed time from trigger to terminal event.
