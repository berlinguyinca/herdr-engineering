### Removed: the 4-hourly main cron pipeline

- Removed `.woodpecker/main-cron.yml` and `scripts/ci/main-cron-gates.sh`. Main is already proven on every push by `.woodpecker/unit-gates-main.yml`, so the schedule re-proved nothing. That pipeline no longer calls `--record-green` or exports `HERDR_CI_STATE`, and the tests that only covered the cron and its memo are gone. The Woodpecker cron "main-unit-gates" itself is deleted separately in the server.
