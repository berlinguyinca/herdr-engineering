-- Only numeric counters and whitelisted grouping fields. No prompts, responses or credentials.
CREATE TABLE IF NOT EXISTS llm_usage_hourly (
    bucket timestamptz NOT NULL,
    dimension_key bytea NOT NULL,
    dimensions jsonb NOT NULL,
    requests bigint NOT NULL,
    failed bigint NOT NULL,
    input_tokens numeric NOT NULL,
    output_tokens numeric NOT NULL,
    reasoning_tokens numeric NOT NULL,
    cache_read_tokens numeric NOT NULL,
    cache_write_tokens numeric NOT NULL,
    PRIMARY KEY (bucket, dimension_key)
);
CREATE TABLE IF NOT EXISTS llm_usage_seen (
    request_id bytea PRIMARY KEY,
    bucket timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS llm_usage_seen_bucket ON llm_usage_seen(bucket);
