### Add: publish a session's work as a draft pull request from the terminal gateway (#1238)

- Why: the app could review a session's changes but nothing could commit, push or open a pull request (herdr-ios #40).
- With `terminal_gateway.publish_roots` set, a device that may type sees exactly what would be committed and can confirm
  one draft pull request. Protected branches, secrets, repository rules against pushing and `herdr-eng ship` repositories
  are refused; an interrupted UUID request can be checked without repeating it. Off by default.
