### Fix: gh-app-shim no longer switches the App off because of gh's own one-line flow map in hosts.yml

- Why: gh can write a user entry as `berlinguyinca: {oauth_token: ...}`. The shim treated any `{`,
  `}`, `&` or `*` in `hosts.yml` as an unknown host and kept every call on the operator's login. It
  did exactly that on bender, the host with the most `gh` traffic, right after #1114 installed it.
- Now: it fails closed only when a flow map spans lines or contains a host-like key, or the file
  uses an anchor or alias. A one-line flow map under `users:` keeps the App on.
