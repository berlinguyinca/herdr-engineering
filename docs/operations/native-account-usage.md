# Account usage for HerdR

Engineering #1240 prepares a private usage report for native #43. The app reads it through
a separately installed gateway that supports `usage_v1`. This export does not install the gateway
or enable an endpoint on the public control plane. The optional control-plane sweep writes a dedicated file on a host shared with the gateway. Leave the feature unconfigured until an operator maps the correct identifiers. Never put API credentials in this mapping.

```yaml
version: 1
hosts: {}
sections:
  control_plane:
    roles: [control-plane]
    values:
      native_usage:
        owner: operator
        path: /example/private/usage.json
        accounts:
          - provider: Example
            account: Work
            source: llm-proxy
            project: garden
            key_id: example-key-id
      usage:
        prices:
          - {model: example-model, input: 1, output: 2, cached: 0.5}
```

In the **separate gateway configuration**, set `terminal_gateway.native_report`
to the exact same file, here `/example/private/usage.json`. The service
accounts must share access as the same user.


Use a directory owned by the service user with mode 0700. The owner must equal the authenticated gateway user. Existing schedule exports are never overwritten. The gateway requires control access, a local gateway and a file owned by its user with private permissions. A schedule and a separate usage report need distinct configuration.

Each entry maps one exact project, source and key identifier. Supported sources are llm-proxy and llm-gateway. Avoid mapping two sources for the same requests. Shared display aliases combine their scopes. Prices use USD per million tokens. Days with missing rates remain unpriced. The 30-day view can be partial when raw event retention is shorter. Hourly totals lack the account identifier and cannot safely be assigned to a particular account. Unknown token counts contribute no tokens to the displayed lower bound and make the affected day unpriced. Optional session_remaining_percent and weekly_remaining_percent are operator estimates. Omit them when unavailable. The sweep timestamp describes the report, not a live quota lookup.

The projection reads token events on the normal maintenance sweep. No device receives admin access, the operator mapping or raw token events. Verify with an isolated local control-plane repository and a temporary gateway before enabling on any shared host.

Each daily count saturates at the largest signed 64-bit integer. Treat that
value as a lower bound. Overflow makes the affected day unpriced and leaves
other accounts independent.
