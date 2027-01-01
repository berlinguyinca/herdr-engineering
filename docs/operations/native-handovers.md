# Reviewed agent handovers

Engineering #1239 adds reviewed_handover_v1 to the overview of a local control gateway only when terminal_gateway.native_handover is true. It defaults off. The original agent and the destination must have distinct verified session identities on that computer. Cross-computer work still uses the editable draft flow, keeping credentials and authorization on the original computers.

The requester sends a fresh request UUID, both native target identities and the minimum necessary context to POST /v1/handovers. The gateway returns a short-lived proposal with an opaque job ID and the exact text to be presented. It rejects slash commands, missing or ambiguous identities and non-idle destinations. A repeated request UUID for a different task is invalid.

Only an explicit human confirmation can submit the displayed prompt to POST /v1/handovers/{job}/dispatch. The gateway compares the prompt and rechecks both sessions inside the change lock. An unanswered network request is ambiguous. Never automatically send it again. Use GET /v1/handovers/{job} to look up status. A matching result requires the exact user turn and one reply beginning with the unique reference. A reply does not establish that the task succeeded.

DELETE /v1/handovers/{job} cancels a prepared request. Once sent, it stops tracking only. No interruption keystroke is sent. Submission has no generic cancel primitive in the native agent interface. This feature neither runs unattended tasks nor copies agent credentials. Prompt text is retained in memory for at most five minutes of eligibility. A cancellation or dispatch drops the stored prompt. Inactive proposals are pruned on access. The identifier expires after one day or a gateway restart. Access is scoped to the requesting user and node, and audited dispatches exclude message bodies.

Validate with tests/test_native_handover.py and a pair of disposable, offline local agents. Check cancellation, changed session, changed prompt, an unanswered submission, a duplicate confirmation and an exact tagged reply. Do not enable this feature in a shared gateway without separate operator authorization.
