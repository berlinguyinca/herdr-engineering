### Fix: recover artifacts when enabling API keys

- Keyed startup warns when the registry contains artifacts from the former keyless operator. Access denials retain the existing privacy-preserving response.
- With writers stopped and the database backed up, set the destination operator key in an environment variable such as `ADOPTION_KEY`. Run `python -m herdr_engineering.control_plane.open_owner --fleet-config /path/to/fleet-config.yaml --to-key-env ADOPTION_KEY` to preview the count. Supply the new fleet file containing both the operator mapping and the PostgreSQL DSN. Confirm the target account before adding `--apply`.
- This transfers **all** artifacts created by the anonymous operator to one configured operator. Run it only when the operator is entitled to the entire set. Existing ACL conflicts abort the transaction. Historical grant attribution and unrelated grants stay intact. Restore the backup for rollback.
