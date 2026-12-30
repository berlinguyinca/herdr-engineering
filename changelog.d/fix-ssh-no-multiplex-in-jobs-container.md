### Fixed: the CI report relay and the deploy hive probe no longer multiplex ssh inside herdr-jobs

- The mounted host `~/.ssh/config` has `Host * ControlMaster auto` with a ControlPath directory the container lacks, so `ssh hive` authenticated and then failed with "unix_listener: cannot bind" (exit 255). `ci_report_relay.py` and deploy.sh's `ci_relay_reaches_hive` now pass `-oControlMaster=no -oControlPath=none -oControlPersist=no`, so the probe passes and deploy.sh retires `herdr-ci-report-relay.timer`.
