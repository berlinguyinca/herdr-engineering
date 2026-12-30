### Added: Compare the dashboard API against a restored PostgreSQL copy
Record and replay twelve dashboard reads against a private restore using `python -m scripts.record_api_contract`. The comparison reports changed routes without printing response data.
