### Change: fleet rollout and session recovery no longer require Pi missions

- Why: Pi Engineering removed missions (berlinguyinca/pi-engineering#749). Its sessions still had to advertise `mission.resumeAfterMaintenance` and send an empty mission list, because the rollout otherwise reported `bootstrap_required`.
- A session that sends neither is now upgraded and recovered as a session without missions.
- A session on an older runtime that still reports a mission is handled as before, and still needs the resume capability.
