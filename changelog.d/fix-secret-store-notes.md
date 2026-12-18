### Fix: secret store review notes

- `herdr_engineering/secrets.py`: registry `optional`/`external` accept only real YAML booleans (`optional: "false"` is now a `SecretError`, it no longer counts as optional), and a scalar `env`/`consumers` string is wrapped instead of split into characters.
- `herdr-eng doctor` always suggests `herdr-eng secret fix-perms` for a store directory with the wrong mode; for a store path that is not a directory it suggests moving it aside (nothing is deleted), and `secret fix-perms` now fails with that message instead of `nothing to fix`.
- Test and changelog wording corrected to describe what the inode-bound repair actually guarantees.
