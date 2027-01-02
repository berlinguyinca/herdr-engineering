### Add: opt-in workspace inspection for native clients

- A control client can browse a checkout's tracked text files, recent commit subjects and the pane's cached agent report when the host explicitly lists that checkout in both workspace_roots and review_roots.
- The endpoint is off by default, rejects SSH forwarders and refuses stale session identities. It never runs an agent or writes a checkout.
