# Compare dashboard responses on a restored database

Use an isolated local PostgreSQL restore, never a production database. The tool
opens the restore over a Unix socket, reads its data in a read-only transaction
and serves the loaded state through a temporary loopback API with a random viewer
key. It does not run migrations, restore a backup or connect to an existing web
server. Use the same frozen copy and PostgreSQL role for both revisions.

From the baseline checkout with the project's development environment active:

```sh
mkdir -p -m 700 .herdr-test
python -m scripts.record_api_contract --restored-socket /absolute/socket/directory \
  --database dashboard_restored --user reader --record .herdr-test/baseline.json
```

From the candidate checkout use the same arguments, replacing `--record` with
`--replay` and referencing the original recording by absolute path. A match exits
zero. A change exits one and lists affected routes. Recordings contain private
responses. Keep them in an ignored private directory. New files are created
with mode 0600 and existing files are never overwritten.

The request list is in `tests/control_plane/fixtures/api_contract_calls.json`.
The recording pins the repository clock for both runs, including host freshness. Use `--as-of` with UTC epoch seconds to choose the initial instant.
Comparisons preserve status, field presence, nulls, array order and stored event
timestamps. Computed report ages and the health probe's build identifiers are
normalized. Before changing a baseline, investigate legitimate time-window or
freshness transitions as well as code changes.
