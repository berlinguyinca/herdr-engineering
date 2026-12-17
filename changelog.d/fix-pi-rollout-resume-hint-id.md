### Fix: pi-rollout resumes a restarted pane by the session id pi prints on /quit

- Why: herdr's path agent_session gives the session file name, whose uuid can differ from the header id pi resumes by; the rollout typed `pi --session <file-name uuid>`, pi answered "No session found", and the canary was left at a shell (bender w34:p2, 2026-12-16).
- Now the resume hint printed after /quit wins over the planned id; the record keeps both (`session_source: resume_hint`, `planned_session_id`), and verify and rollback accept either id.
