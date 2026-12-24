### Fix: remove the tests of the removed polling review scripts

- Why: #1202 deleted `deploy/ci-review/always-on-review.py` and `ai-review.py` (#1093) but left `tests/ci_review`, where every module loads one of them. On `main` that directory is 91 failed, 592 errors, 4 passed.
- What stays: `tests/ci_review/test_review_worker.py` checks that `review-worker.py` still parses as Python 3.9 and builds the same read-only reviewer command line as `ship`.
- What is no longer tested: `deploy/ci-review/review_fanout.py` (accounts, failover, the Slurm executor, the usage outage) and the worker's gate, mirror and job. They were only ever driven through the removed coordinator, and `review_fanout.py` cannot be imported without it.
