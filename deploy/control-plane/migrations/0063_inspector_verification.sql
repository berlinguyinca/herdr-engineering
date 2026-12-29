-- Evidence only. A successful comparison alone does not authorize a deletion.
CREATE TABLE IF NOT EXISTS verification_record (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts timestamptz NOT NULL DEFAULT clock_timestamp(),
    ok boolean NOT NULL,
    backfill_at timestamptz,
    sample_size integer NOT NULL,
    seed bigint NOT NULL,
    counts jsonb NOT NULL
);
