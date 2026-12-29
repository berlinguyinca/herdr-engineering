-- Only numeric counters and whitelisted grouping fields. No prompts, responses or credentials.
CREATE TABLE IF NOT EXISTS llm_usage_hourly (
    bucket timestamptz NOT NULL,
    dimensions jsonb NOT NULL,
    requests bigint NOT NULL,
    failed bigint NOT NULL,
    input_tokens bigint NOT NULL,
    output_tokens bigint NOT NULL,
    reasoning_tokens bigint NOT NULL,
    cache_read_tokens bigint NOT NULL,
    cache_write_tokens bigint NOT NULL,
    PRIMARY KEY (bucket, dimensions)
);
CREATE TABLE IF NOT EXISTS llm_usage_seen (
    request_id text PRIMARY KEY,
    bucket timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS llm_usage_seen_bucket ON llm_usage_seen(bucket);
