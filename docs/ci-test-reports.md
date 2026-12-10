# Publish CI test reports

The CI dashboard receives structured JUnit XML separately from Woodpecker run status. Missing reports mean **no report received**, not zero tests. The uploader publishes one report file for a run; use your test runner's combined JUnit output when it produces multiple files. Tests and their failure details are normalized, bounded and redacted by the control plane. Raw XML and test stdout are not retained.

Install HerdR Engineering in the CI environment, or run the module from its checked-out repository with Python 3.12+. No additional uploader dependencies are required.

```sh
# Supply this through the CI secret store, not a literal command or logged argument.
export HERDR_ENGINEERING_API_KEY
export HERDR_ENGINEERING_CONTROL_PLANE_URL=https://herdr.example

python3 -m herdr_engineering.ci_report_upload junit.xml \
  --repository org/app --run-number 123 --branch main --revision "$CI_COMMIT_SHA"
```

`HERDR_ENGINEERING_API_KEY` must be a control-plane **operator** key. Viewer and ingest-only keys cannot upload reports. Use HTTPS for traffic outside a trusted local network. The command refuses redirects, embedded URL credentials, non-HTTP URLs, query strings and fragments. A failed upload exits nonzero and prints a bounded diagnostic without echoing credentials, XML, response bodies or destination URLs.

For the intentionally open deployment on the trusted Tailnet (configured with empty API keys as described in [the deployment guide](../deploy/control-plane/README.md)), supply the explicit `--allow-open` flag and leave `HERDR_ENGINEERING_API_KEY` unset:

```sh
# Woodpecker supplies CI_REPO, CI_PIPELINE_NUMBER, CI_COMMIT_BRANCH and CI_COMMIT_SHA.
unset HERDR_ENGINEERING_API_KEY
python3 -m herdr_engineering.ci_report_upload junit.xml --allow-open --control-plane http://dev.lan
```

This sends no authentication header. Without `--allow-open`, a missing key remains an error. The flag does not bypass server authentication: a keyed server rejects uploads without a key. If a key is present, it is validated and sent normally even with the flag. Use this mode only for an intentionally open server reachable through the trusted Tailnet; it does not change the server’s global authentication configuration.

The uploader reads the following environment defaults; explicit options override them. Woodpecker supplies repository, run number, branch and revision. The control-plane URL and optional internal repository ID are operator configuration.

| Option | Environment default |
| --- | --- |
| `--control-plane` | `HERDR_ENGINEERING_CONTROL_PLANE_URL` |
| `--repository` | `CI_REPO` |
| `--run-number` | `CI_PIPELINE_NUMBER` |
| `--branch` | `CI_COMMIT_BRANCH` |
| `--revision` | `CI_COMMIT_SHA` |
| `--provider-repo-id` | `CI_REPO_ID` (optional, user-configured internal Woodpecker repository ID) |

`CI_REPO_ID` is a compatibility default for an explicitly configured internal Woodpecker repository ID; Woodpecker 3.18 does not supply it automatically. Do not substitute `CI_REPO_REMOTE_ID`, which identifies the repository in its forge and can differ from the internal Woodpecker ID. The InferWeave relay uses its allowlisted internal ID `116`.

Repository, positive run number, branch and revision are required. The provider repository ID is recommended to distinguish repositories with equal names on different forges. It must match the identity reported by Woodpecker. If omitted, HerdR links the report only when the retained observations uniquely match its exact repository, run number, branch and revision. Reports uploaded before a run is observed can link on a later refresh. Ambiguous or unmatched reports remain explicitly unlinked; HerdR never chooses a provider by name alone. The report must be UTF-8 XML of at most 1 MiB, with at most 5,000 cases and no DTD/entity declarations. The response is bounded to 2 MiB; network operations use a 15-second timeout.

## Zero-config counts from CI logs

A project that uploads nothing still gets test counts. After each poll the control plane reads the step logs of recently finished
Woodpecker runs itself, with its own server-side token, and keeps what the test runners printed. Nothing is added to a pipeline and no
credential goes into CI, so it works for any project whose runs the control plane can see.

What is read, and what is kept:

- Each runner is recognised only by its own summary line: pytest, `node --test` and other TAP (bats, prove), cargo, `go test -v`,
  jest and vitest, surefire, ScalaTest/sbt, gradle, Karma and `unittest`. Output that matches none of them yields nothing; a count is
  never guessed from words such as "passed".
- The counts of every recognised summary in a run are **summed** across its steps and across the suites inside a step. The sum is a
  heuristic: a project that prints one suite twice, or runs the same tests in two steps, counts them twice.
- For runners that print one line per test (TAP, cargo, `go test -v`, pytest `-v`, jest/vitest verbose, ScalaTest, gradle; surefire names only its failures) HerdR also keeps an
  index of up to 5,000 tests per run: name, suite, status, duration when printed, step and the line range in that step's log. Runners
  that print only totals (Karma, `unittest`) show counts and say "counts only".
- **No log text is stored.** Only counts, runner names and redacted, bounded test names are kept, alongside the run's identity.
- A log larger than `max_log_mib` is not parsed (its summary sits at the end, so a cut log would give wrong numbers). The step is listed
  as not counted.

Clicking a test fetches that step's log live, redacts it, and shows the lines around the range. If the log is shorter than the stored
range, or the test's name is not where the index says, no excerpt is shown and the page says why.

Only the newest 40 analysed runs keep their per-test index in memory; older runs keep their counts only, which bounds the control plane's footprint.

An uploaded JUnit report for the same run always replaces the parsed counts, and parsed reports never use up the retention of uploaded
ones. Parsed tests do not feed flakiness or test-history analysis, because a name read from a log is not a stable identity; JUnit upload
remains the way to get exact per-test results, failure messages and traces, and cross-run history.

Configure it in the central fleet file (no environment variables). Every key is optional and the defaults are shown:

```yaml
control_plane:
  ci_log_tests:
    enabled: true
    runs_per_cycle: 10   # finished runs analysed per poll, newest first, each run once
    max_log_mib: 4       # a step log larger than this is skipped
    window_days: 14      # only runs that finished this recently
```

A run whose logs held no tests is remembered and not read again; if it had finished less than an hour before it was read, it is read once
more after six hours.

## Woodpecker: publish even when tests fail

Keep test execution and upload in separate steps. The test command keeps its real exit status, and the report step runs for either success or failure using Woodpecker’s [status condition](https://woodpecker-ci.org/docs/usage/workflow-syntax#status). This example assumes the HerdR package is already available to the Python image through your approved installation/build process; replace the test command and report path for the project.

```yaml
steps:
  - name: tests
    image: your-project-python-ci-image
    commands:
      - python3 -m pytest --junitxml=junit.xml

  - name: publish-test-report
    image: your-project-python-ci-image
    environment:
      HERDR_ENGINEERING_CONTROL_PLANE_URL: https://herdr.example
      HERDR_ENGINEERING_API_KEY:
        from_secret: herdr_operator_key
    commands:
      - python3 -m herdr_engineering.ci_report_upload junit.xml
    when:
      - status: [success, failure]
```

The shared workspace must preserve `junit.xml` between steps. A test-runner crash may leave no valid report; the upload then fails visibly rather than submitting an empty inventory. No report upload changes deployment permissions or triggers a deployment.

Identical repeated reports are deduplicated. Different reports for the same run become separate attempts. Do not upload different shards as separate attempts: combine their XML into one report first. Retained history has explicit limits, and dashboard counts describe received reports rather than an unbounded complete archive.

## InferWeave: relay native Hive reports to HerdR

Hive cannot reach the private HerdR control plane. Its test runner therefore writes an atomic JSON bundle into `/quobyte/metabolomicsgrp/it/server/woodpecker/artifacts/herdr-inferweave-v1` after native pytest execution. On the headnode the relay runs in the `herdr-jobs` container every two minutes (`deploy/control-plane/jobs/ci-report-relay.sh`), which has an ssh client and the host's `hive` alias, key and `known_hosts` mounted read-only; see "The herdr-jobs container" in `deploy/control-plane/README.md`. The host timer described at the end of this section is the fallback for a host without that container.

The producer names each file `<run_number>-<40 lowercase hex revision>-hive-slurm.json`. Schema version 1 requires exactly these fields:

| Field | Required value |
| --- | --- |
| `schema_version` | Integer `1` |
| `repository` | `InferWeave/inferweave` |
| `provider_repo_id` | Integer `116` |
| `run_number` | Positive integer matching the filename |
| `branch` | Actual nonempty provider branch |
| `revision` | Full 40-character revision matching the filename |
| `suite` | `hive-slurm` |
| `runner_exit_code` | Native test runner exit code as an integer |
| `reported_at` | ISO timestamp including its timezone |
| `xml` | Original native JUnit XML, at most 1 MiB |

The whole UTF-8 bundle is limited to 2 MiB. XML must satisfy the uploader's parser limits. Test counts come from native cases; the relay never synthesizes reports from logs or runner exit codes. Missing or malformed reports remain missing in HerdR.

Before publishing, the relay reads `GET /api/v1/ci/pipeline?repository=116&number=<run>` and requires an available provider run with exactly matching run number, full revision and branch. A matching filename alone is insufficient. A run the control plane reports as removed (the pipeline GET returned 404 while the repository GET still succeeds, so a repository-, auth- or endpoint-level 404 never counts) is skipped permanently: it is never published and is recorded as a `skipped` checkpoint so it is not retried, and the summary line counts it (`N published, M failed, K skipped`; the exit status ignores skips). Mismatched identities, provider/HTTP/auth/timeout errors and unsuccessful uploads remain retryable failures. An operator key is read from `--api-key-file PATH` (either `HERDR_ENGINEERING_API_KEY=value`, other lines ignored, or a single line that is the key itself; the file wins over the environment), else from `HERDR_ENGINEERING_API_KEY`, or explicitly use `--allow-open` for the intentionally open trusted-network deployment:

```sh
python3 -m herdr_engineering.ci_report_relay \
  --source-host hive \
  --source-dir /quobyte/metabolomicsgrp/it/server/woodpecker/artifacts/herdr-inferweave-v1 \
  --control-plane http://dev.lan --allow-open \
  --state-dir "$HOME/.local/state/herdr-ci-report-relay" --once
```

Without `--once`, the process repeats every two minutes. Diagnostics print aggregate published/failed counts without credentials, URLs, filenames, XML or server bodies. A failed one-shot exits nonzero. Neither command runs tests, changes source artifacts, nor triggers deployments.

The source reader uses a static Python program over SSH. Configuration travels on stdin rather than through shell-interpolated filenames. It ignores symlinks and nonregular files, uses directory-relative no-follow reads, caps each read, and returns at most 10 reports per batch. It examines at most 20,000 directory entries and selects the newest 5,000 matching bounded files. It assumes the producer's atomic, immutable-per-run publication contract; acknowledged files with unchanged size and nanosecond modification time skip rereading, and reread content is deduplicated by SHA-256. Changed content in a previously published filename becomes another real report attempt.

Unreadable artifacts contribute to the failed count; permission errors cannot appear as an empty successful batch. A separate private, atomically saved scan cursor rotates through bounded source entries across restarts, so ten newest failed reports cannot indefinitely block older valid reports. The cursor records scan progress only; it does not mark a report delivered, and failed reports remain retryable.

The private state directory contains an atomically replaced, fsynced checkpoint with up to 5,000 acknowledged content hashes and file metadata. Checkpoints advance only after the control plane acknowledges the exact report identity; network failures, refused uploads, and metadata mismatches do not advance them. Existing checkpoint files must be owned by the current user and private. Keep the state directory across upgrades. The source bounds and checkpoint limits describe an operational relay window, not an unlimited historical artifact archive.

For periodic operation on the headnode nothing needs installing: every `deploy.sh` builds and recreates `herdr-jobs`, which runs the relay with its own checkpoint directory `~/.local/state/herdr-jobs/ci-report-relay` (seeded once from the host timer's), and it disables `herdr-ci-report-relay.timer` once the container can reach `dev.lan` and read the report directory over `ssh hive` (otherwise it leaves the timer as it is, re-enabling it if an earlier deploy had disabled it). Do not enable the host timer next to the container job. The key file is mounted by inode: after replacing it, run `docker restart herdr-jobs`. The key file must be mode 0600 (any group or other bit is refused). A host that relays in open mode (`--allow-open`, no `ci-report-relay.env`) never cuts over: the container job skips and `deploy.sh` keeps the host timer. Creating `ci-report-relay.env` AFTER a deploy that mounted the empty placeholder needs a redeploy (the mount source is chosen at deploy time), not just `docker restart herdr-jobs`. The one-time checkpoint seed copies only `checkpoint.json`; a partial seed is not retried (harmless: reports are idempotent). On a host WITHOUT the jobs container, maintain an isolated released checkout at `$HOME/IdeaProjects/herdr-ci-report-relay-runtime` and install the user unit templates from `deploy/control-plane/herdr-ci-report-relay.service` and `.timer` into `$HOME/.config/systemd/user/`. The service explicitly uses that host checkout as its working directory and `PYTHONPATH`, keeps state under the systemd user state directory, and uses the existing host SSH configuration. An optional private `$HOME/.config/herdr-engineering/ci-report-relay.env` can supply `HERDR_ENGINEERING_API_KEY`. Adjust the unit's endpoint/open-mode arguments when deploying to a keyed or different server.

```sh
systemctl --user daemon-reload
systemctl --user enable --now herdr-ci-report-relay.timer
systemctl --user start herdr-ci-report-relay.service
systemctl --user status herdr-ci-report-relay.timer
```

Unit installation and a genuine provider run are required for operational acceptance. Local transport/parser tests do not prove that a production Hive run has published a report.
