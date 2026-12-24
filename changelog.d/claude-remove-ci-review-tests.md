### Remove: the leftovers of the polling reviewer

- Why: #1202 deleted `deploy/ci-review/always-on-review.py` and `ai-review.py` (#1093) but left `tests/ci_review`, where every module loads one of them. On `main` that directory was 91 failed, 592 errors, 4 passed.
- Removes `tests/ci_review`, and `deploy/ci-review/review_fanout.py` and `review-worker.py` (reviewer accounts, the Slurm executor and its cluster side). Neither works without the removed scripts, and the fan-out was never enabled.
- This takes back the Slurm fan-out and reviewer accounts listed as a feature in this release: they never ran outside tests.
