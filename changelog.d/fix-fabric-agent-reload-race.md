### Fixed: reloading a running macOS fabric agent could leave it stopped

**Why.** `launchctl bootout` can return 0 before launchd has removed the service. The immediate
`bootstrap` then answered `5: Input/output error`, the `load -w` fallback failed too, both errors went
to `/dev/null`, launchd finished the removal, and nothing was loaded: `scripts/fabric-agent-load.sh`
exited 1 having stopped the agent.

**What changes.**

- After `bootout` the loader waits until `launchctl print` no longer sees the label, up to 15s
  (`HERDR_FABRIC_AGENT_BOOTOUT_WAIT`). An absent label is not waited for.
- `bootstrap` is retried a few times, stopping once the label is loaded; `load -w` stays the fallback.
- A failed load prints launchctl's last bootstrap error, and a missing GUI session is named as one
  possible cause rather than the cause.

**Tests.** `tests/test_fabric_agent_macos_load.py` adds stub-launchd cases for a lingering label, a
refused bootstrap, no wait for an absent label and the reported error, plus a real-launchd reload of a
slow-to-exit job (skipped without a macOS gui domain).
