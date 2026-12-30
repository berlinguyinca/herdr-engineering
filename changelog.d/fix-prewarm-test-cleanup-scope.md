### Fixed: deploy tests no longer remove a live production prewarm

- The real-docker prewarm tests in `tests/test_deploy_coordination.py` cleaned up with `docker rm -f` on every container named `herdr-cp-prewarm-*`. Run on a host mid-deploy, that removed the real checkpoint prewarm (seen as exit 137 after an hour of replay on 2026-12-18).
- Each test now labels its container with a unique `herdr.test-prewarm=<uuid>` and only lists, asserts on and removes containers with that label.
