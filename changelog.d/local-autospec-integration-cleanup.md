### Remove: dead and conflicting autospec integration

- `herdr_engineering/pi_autospec.py` is removed with its test. Nothing imported it: no module, no command, only `tests/test_pi_autospec.py`, which tested the module alone. The Pi mission path that runs is `mission_activity_feed.py` into `control_plane/mission_activity.py`; `STATUS.md`, `IMPLEMENTATION_RECONCILIATION.md` and `docs/acceptance-matrix.md` name that now.
