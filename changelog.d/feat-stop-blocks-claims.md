### Add: Emergency STOP refuses scheduler execution claims and CI fix dispatch

- Why: STOP only stopped watcher admission; no session launch honoured it (issue #1257).
- While STOP is engaged, or its state cannot be read, the control plane refuses the fabric scheduler's execution claim and the automatic CI fix dispatch in the same transaction as the claim. Jobs already claimed are not recalled.
- Each engagement adds one urgent `emergency_stop` decision inbox item.
- New `herdr-eng console stop|status|release`. `status` lists what STOP does not cover yet.
