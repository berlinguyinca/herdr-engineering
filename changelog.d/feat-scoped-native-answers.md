### Fix: recheck the target of a native decision

- Control clients can send the complete native pane and session identity with a screen-bound answer. The gateway checks it inside the answer lock and withholds Return if the session changes after inserting text. Existing screen-only clients remain compatible.
