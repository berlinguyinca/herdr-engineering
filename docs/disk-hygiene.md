# Disk hygiene (default on)

Five pieces, all on by default. Agents delete what they create through one allow-listed command;
timers clean up what they forgot.

## 1. `herdr-eng cleanup`: the sanctioned removal command

```
herdr-eng cleanup --scope {worktree,target,docker,tmp} --path P [--merged-ok] [--dry-run] [--json]
herdr-eng cleanup --print-run-args        # docker run arguments that make a container reapable
```

It replaces raw `rm -rf`, `git worktree remove` and `docker rm`, which the Claude Code permission
classifier blocks. It is not a bypass:

| Check | Applies to |
|---|---|
| path is inside an agent-owned root and is not the root itself | all path scopes |
| no `..`; no symlink anywhere below the root; inner symlinks are never followed | all path scopes |
| entry is owned by the current uid | all path scopes |
| no running process has its cwd, executable or an open file inside (`ps` + `lsof`; on Linux without `lsof` the `/proc` fds and cwds are used). If neither source works the command refuses. The check runs last, right before each removal, and the reaper repeats it per worktree | worktree, target, tmp |
| refuses repo main checkouts and non-worktrees | worktree |
| refuses a dirty tree (uncommitted or untracked files) and skip-worktree/assume-unchanged entries (hidden edits) | worktree |
| refuses commits that are on no remote ref; `--merged-ok` relaxes only if the commits are patch-merged into `origin/main` or `gh` reports the PR MERGED for the same head branch, origin owner and a head SHA equal to the HEAD being removed (fork PRs, reused branch names and commits made after the lookup do not match). A CLOSED but unmerged PR does not excuse unpushed commits | worktree |
| must be a Cargo `target` (build markers, sibling `Cargo.toml`), no tracked files, no active build lease (refused while one is held) | target |
| only under fixed temp roots (`/tmp`, `/private/tmp`, on macOS the per-user `/var/folders/...` temp dir, and the scratch root `claude-<uid>`; never `$TMPDIR`); a target that touches a `claude-<uid>` directory follows the scratch rule below; refuses anything that is, is inside or contains a git repository of any layout (normal, bare, separate git dir; detected by content, use `--scope worktree`), a `.keep` marker, and a tree with foreign-owned entries, read-only directories or special files (verified before anything is deleted) | tmp |
| scratch rule: a path is scratch-touching if it or an ancestor is named `claude-<uid>`, or anything below it is (unbounded walk; any walk error fails closed; symlinked and foreign-owned `claude-<uid>` dirs count too). A scratch-touching target is removable only when it is exactly one session `<claude-uid>/[<project>/]<uuid>` or a path inside one, the innermost `claude-<uid>` deciding, with no other `claude-<uid>` nested in it, and the session is not the caller's own, not live (recent transcript) and idle for 48 h. Everything else that touches scratch (the root, a `<project>`, a parent of a root, the caller's own session, a container of sessions) is refused as `scratch_protected`. Comparison is by device/inode, so letter case does not matter on macOS. The caller's own session is recognised only when one of this process's ancestors is the Claude process recorded in `~/.claude/sessions/<pid>.json` | tmp |
| refuses ignored-but-present files that are not rebuildable output (`.env`, local DBs; allowed: `target`, `node_modules`, `.venv`, `venv`, `__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `.tox`, `*.egg-info`, `dist`, `build`, `coverage`, `.next`, `.gradle`, `.cache`, ... plus `disk_hygiene.rebuildable`), and any such directory that contains a nested git repository | worktree |
| container must carry label `herdr.ephemeral=1` and be stopped | docker |

Default roots (agent-created locations only): `~/.local/share/worktrees`,
`~/.cache/herdr-engineering`, `/tmp/claude-<uid>`. For `--scope worktree`, autospec's `/tmp/wt-*`
directories are roots too. `~/IdeaProjects` and `~/work` are the user's
own repos and are not roots. There is no `--root` flag and no env var: extra roots come only from
`disk_hygiene.roots` in the user config `~/.config/herdr-engineering/config.yaml`; repo-local
config (`./herdr-engineering.yaml`, `./config/...`) is never read for this. Exit codes: 0 done,
1 refused (`--json` prints `{"refused": code}`), 2 usage.

### Permission allow rule

Added by `herdr-eng workflow install` on the FIRST install of the hooks only (part of `scripts/install.sh`, step 7c),
into `~/.claude/settings.json`:

```json
{ "permissions": { "allow": ["Bash(herdr-eng cleanup:*)"] } }
```

The rule is exactly `Bash(herdr-eng cleanup:*)`. If you remove it, that is respected: it does not
count as drift and `workflow repair`/re-install never re-adds it (only uninstall + install does).
`workflow install`/`repair` on a host that installed the hooks earlier offers the rule once too (an "offered" marker records it). The same install adds one line to the SessionStart "Engineering defaults" reminder telling agents
to use `herdr-eng cleanup` and `docker run $(herdr-eng cleanup --print-run-args)`. For pi, codex and
opencode, add the equivalent allow entry for the command prefix `herdr-eng cleanup`.

## 2. Worktree reaper (hourly)

`herdr-eng disk-hygiene run --only worktrees [--dry-run] [--json]`

For each repository (config `disk_hygiene.repos`, otherwise main checkouts found under the roots) it
walks `git worktree list` (repos are discovered from the worktrees found in the agent roots; only
worktrees inside an agent root are ever reaped, never the user's own). It decides by PR state and git cleanliness, never by path
(see `candidates.py`: "never remove a worktree by path heuristics"):

| Situation | Action |
|---|---|
| PR merged (or closed with nothing unpushed), tree clean | remove worktree and the `target/` inside it |
| PR closed, not merged, commits on no remote | keep |
| no PR, idle longer than `worktree_ttl_days` (7), clean, fully pushed | remove |
| PR open; PR state unknown (gh missing/offline/not GitHub) | keep |
| activity within `min_idle_hours` (2); locked; running process; dirty; unpushed | keep |
| registration whose directory is gone | reported as kept (`missing_directory`); never pruned (the volume may be unmounted) |

PR state comes from `gh pr list --head <branch> --state all`, matched on head branch, head SHA == the worktree HEAD and head repo owner == origin owner (otherwise no PR: the TTL path); a gh failure keeps the worktree; `pr_source: git` uses local ancestry
into `origin/main` for offline hosts. The removal itself is the `cleanup --scope worktree` code, so
the reaper cannot do what the command refuses. The reaper checks the cheap local facts (dirty, hidden index, ignored files) before any network PR lookup, never runs a repo-wide `git worktree prune` (git drops the registration of the worktree it removes), and uses `--git-dir=<common dir>` so bare and separate-git-dir repositories work. Pass `--ttl-days 0` to treat every idle orphan as expired. A `CARGO_TARGET_DIR` outside the worktree is not
touched here; use `herdr-eng build-cleanup`.

### Finished worktrees in your own directories (`finished_roots`, opt-in)

Agent roots are the only places cleaned by default. To also reap finished worktrees that sit directly in a
directory of your own, list it:

```yaml
disk_hygiene:
  finished_roots: ["~/IdeaProjects"]   # default: []. Absolute paths; anything else disables the destructive jobs
```

This is not `roots`: it gives `herdr-eng cleanup` and the other jobs no rights there. Only the `worktrees`
job acts on it, only on linked worktrees that are **direct children** of a listed directory (main checkouts,
symlinks and deeper directories are never touched), and only when all of these hold:

| Condition | Kept as |
|---|---|
| clean, no skip-worktree/assume-unchanged entries, no initialised submodules | `dirty`, `hidden_index_state`, `submodules` |
| not locked; no merge, rebase, cherry-pick, revert or bisect in progress | `locked`, `operation_in_progress` |
| no process using it | `in_use` |
| idle for `max(worktree_ttl_days, 3)` days | `recent_activity` |
| HEAD reachable from a branch or PR head `origin` advertises now (`git ls-remote`, not tracking refs) | `not_on_remote`, `remote_unreachable` |
| no open PR for the branch or containing HEAD (`gh`, also with `pr_source: git`; a gh failure, or a remote that is not on GitHub, is unknown) | `pr_open`, `pr_unknown` |
| no git repository inside the ignored files | `nested_repository`, `ignored_files` |

A tip that was never fetched cannot be walked, so a HEAD that is only behind it is kept until a fetch.

**Ignored files are archived, not a reason to keep.** Everything ignored that is not rebuildable output,
plus secret-looking files (`.env`, `*.pem`, `*.key`, `*.db`, ...) inside build output, goes into the archive.
**Not archived, and gone after the removal:** all other build output, including what your own
`disk_hygiene.rebuildable` patterns match, and everything, secret-looking files included, inside `node_modules`, `.venv`, `venv`, `__pycache__`,
`.mypy_cache`, `.pytest_cache`, `.ruff_cache` and `.hypothesis`. The archive is
`<state>/worktree-archive/<name>-<head>-<time>.tar.gz` (`<state>` is `$HERDR_ENGINEERING_STATE`, default
`~/.local/share/herdr-engineering/state`; directory 0700, files 0600). The archive is read back and compared
by SHA-256, and compared with the worktree once more right before the removal; any failure or change keeps the
worktree, and an archive is never overwritten. A run that keeps the worktree leaves no archive or manifest line,
unless git had already started deleting: then both stay, as the only copy. Rebuildable here
means the cleanup list, `disk_hygiene.rebuildable`, and `.angular`, `DerivedData`, `.dd`, `.dd-device`,
`.nyc_output`, `.bloop`, `.metals`, `.scala-build`, `.bsp`, `.hypothesis`, `.eslintcache`, `go.work.sum`,
`next-env.d.ts`, `coverage.json`, `*.pyc`, `*.tsbuildinfo`. Archives are never pruned automatically and may
hold secrets; delete them yourself when you no longer need them.

Before removal HEAD is pinned as `refs/worktree-archive/<name>` and a line is appended to
`<state>/worktree-archive/manifest.jsonl`. Its `restore` field is a shell command that re-creates the
worktree (detached at the pinned commit; the `branch` field names the branch it was on) and unpacks the
archive. `--dry-run` writes nothing.

## 3. Docker sweep (nightly 03:30)

`herdr-eng disk-hygiene run --only docker [--dry-run] [--json]`

1. remove containers labelled `herdr.ephemeral=1` that are exited/created/dead for more than 1 h;
2. `docker volume prune -f --all --filter label=herdr.ephemeral=1`;
3. unused **anonymous** volumes: from `docker volume ls -qf dangling=true`, only a volume whose name is
   64 hex characters, with no label other than docker's own anonymous marker (so no compose/project
   label), that no container (running or stopped) references, and whose `CreatedAt` is older than
   `docker.volume_min_age_hours` (24). Each is checked with `docker volume inspect` and removed with
   `docker volume rm <id>`, never a blanket prune. Every test run that starts a database container
   without a named volume leaves one. Named volumes are never touched. Dry run reports `would_remove`
   under `volumes`.

`docker builder prune` has no label filter and `docker image prune` removes any dangling image, so
both are opt-in (`docker.builder_prune: true` with `builder_keep_storage`, `docker.image_prune: true`)
and off by default.

Unlabelled named volumes (databases, registries, corpora) are never touched. Start test containers with

```
docker run $(herdr-eng cleanup --print-run-args) ...     # --rm --label herdr.ephemeral=1
```

or `HERDR_DOCKER_RUN_LABELS="--rm --label herdr.ephemeral=1"` in your harness. Testcontainers users:
set the container label `herdr.ephemeral=1` in the module config.

## 4. Machine jobs: tmp, xcode, lowdisk

`herdr-eng disk-hygiene run --only {tmp,xcode,lowdisk} [--dry-run] [--json]`. All three go through the
same `cleanup` checks (confined root, owned by this uid, no symlink followed, no process using the path)
and fail closed.

**`tmp`** (hourly)

- `pytest-of-<user>/pytest-N` run directories under the system temp roots (`/tmp`, `/private/tmp`, the
  macOS per-user temp dir): everything beyond the `tmp.pytest_keep` (3) newest per `pytest-of-*` dir, and
  idle for `tmp.min_age_hours` (6). pytest only trims within one basetemp lineage; parallel and xdist
  runs leave many. A git repo inside a run dir does not block removal (test suites make them there).
- Orphaned test PostgreSQL servers: a `postgres` postmaster whose parent is init (ppid 1), older than
  `tmp.min_age_hours`, with no client backend, nobody else naming its data dir, and a data dir directly
  under a temp root named `*-pg-*` (`host-pg-*`, `registry-pg-*`) or below `pytest-of-*`. It is stopped
  with `pg_ctl -D <dir> stop -m fast` and, once the process is gone, the data dir is removed. A data dir
  outside the temp roots (for example `~/.hq/m1/recovery-pg0`) is never touched. `tmp.postgres: false`
  turns the server part off.
- Abandoned, stopped test PostgreSQL data dirs: a `*-pg-*` directory (`host-pg-*`, `registry-pg-*`)
  directly under a temp root that holds a data area (`base/`, `global/` or `PG_VERSION`, in the dir or
  one level below, for example `host-pg-xxxx/data`; an interrupted `TemporaryDirectory` cleanup often
  leaves `base/` without `PG_VERSION`). The whole directory is removed when it is owned by this uid
  (no symlink followed), no live postmaster owns it (`postmaster.pid` absent, or its pid is dead or
  belongs to another kind of process; an unreadable pid file keeps it), nothing under it changed for
  `tmp.min_age_hours`, and no process has it as cwd, open file or argument. Dry run reports
  `would_remove` under `stale_postgres`. Part of the `tmp.postgres` switch.
- Idle pytest basetemps (`pytest --basetemp=DIR`, which pytest never cleans up after the run) under the
  directories you list in `tmp.basetemp_roots`. Opt-in; the default `[]` does nothing:

  ```yaml
  disk_hygiene:
    tmp:
      basetemp_roots: ["~/.cache/hpt"]   # absolute or ~ paths, user config only
      basetemp_idle_hours: 24
  ```

  Only a directory recognised by its content as a basetemp is removed, so scripts, logs and checkouts next to
  or above it stay. It is recognised when it is not empty and either every entry is a real `popen-gw<N>`
  directory (xdist), or every entry is a directory whose name ends in a digit or a `<name>current` symlink
  with an absolute target `<name><N>` in the same directory, at least one of which points at an existing
  directory. One other entry (a file, `.git`, a lock file a test put next to the worker dirs, any other name)
  keeps it. The roots are searched 4 levels deep, never through a symlink, never inside a directory that holds
  `.git` (file or directory) and never inside a basetemp; a configured root is never removed, and a missing
  one is ignored. It goes when nothing under it changed for `tmp.basetemp_idle_hours` (24) and no process has
  it as cwd, open file or argument. Rows are reported under `basetemp`.

  A basetemp can hold hundreds of thousands of files. The job has no run-time limit (systemd `oneshot`,
  launchd) and a new run does not start while one is running. A removal that is stopped or fails half way
  leaves a directory that is still recognised (the `current` links and what they point at go last); it counts
  as changed, so a later run finishes it after another idle period.

**`xcode`** (hourly, macOS only; a clean no-op elsewhere)

- `~/Library/Developer/Xcode/DerivedData/<Project>-<hash>` and the repo-local `.scratch/dd-*`, `.dd`,
  `.dd-device` and `*/AXDerivedData` inside the repositories and worktrees found under the agent roots
  (or `disk_hygiene.repos`). Removed only when nothing under them changed for `xcode.min_idle_days` (2),
  no process references them (cwd, open file, or an argument such as `-derivedDataPath`), and git tracks
  nothing in a repo-local one. `ModuleCache.noindex`, `SDKExplicitPrecompiledModules` and
  `CompilationCache.noindex` in the global directory are kept.

**`lowdisk`** (every 15 minutes, macOS only)

- A guard against swap filling the disk when agents leave iOS simulators booted. Does nothing while the
  home volume has at least `lowdisk.min_free_gb` (15) free. Below it, `xcrun simctl shutdown <udid>` is
  run for each booted simulator that no process names by UDID (`xcodebuild -destination id=...`,
  `simctl`, ...). A simulator's own processes do not count: paths under its
  `CoreSimulator/Devices|LocalDevices/<udid>` directory, `launchd_sim` and everything running inside it, and
  the CoreSimulator runtime processes are ignored; any other mention (`-destination id=`, `simctl` args, a
  script) still keeps it, and an unreadable process list shuts nothing down. An `xcodebuild` aimed at a
  simulator by name (no UDID) could be using any of them, so then none is shut down. Simulators are never
  erased or deleted.
- After the shutdown step, the contents of `data/Library/Application Support/PRBPosterExtensionDataStore`
  (a known simulator bug grows it on every UI-test boot, tens of GB) are removed for every simulator that is
  not booted (including ones just shut down). The path comes from simctl's `dataPath`; a symlinked store or
  one not owned by this uid is refused, only its children are removed, and the directory itself stays (iOS
  recreates a default poster on the next boot; apps and test data are untouched). A booted simulator is never
  touched. The report lists `poster_stores` per device: `cleared` / `would_clear` with `bytes`, or `kept`
  with a reason (`booted`, `no_store`, `in_use`, `unsafe_path`, ...), or `partial` when removal failed
  midway. The simulator state is re-read from simctl just before clearing, a simulator some process still
  references (for example `simctl boot <udid>`) keeps its store, and so does a store a process is using.
  `lowdisk: false` turns it off on its own.

## 5. ai-sync backups (daily 04:15, macOS and Linux)

`herdr-eng disk-hygiene run --only ai-sync [--dry-run] [--json]`

ai-sync writes a config snapshot to `~/.ai-sync-backups` on every pull and never prunes. This job removes
snapshots older than `ai_sync.max_age_days` (7), but always keeps the newest `ai_sync.keep` (20) whatever
their age.

- Only real directories (never symlinks) directly in `~/.ai-sync-backups` whose whole name is a real UTC time
  `YYYY-MM-DDTHH-MM-SS-mmmZ` are candidates. Everything else is never touched.
- Age comes from the name, not the modification time. A future timestamp is never removed.
- Removal passes the same checks as the machine jobs (confined root, owned by this uid, no process using it).
- The report lists removals and refusals in `items`; routine keeps are only counted in `kept`. Without the
  directory the job reports `skipped` (`no_backups_dir`).

## Config and opt-out

```yaml
disk_hygiene:            # every key optional; default is on
  enabled: true
  repos: []              # default: discover under roots
  roots: []              # extra agent roots (user config file only)
  finished_roots: []     # reap finished worktrees directly inside these (see above; opt-in)
  worktree_ttl_days: 7
  min_idle_hours: 2
  pr_source: gh          # gh | git
  worktrees: {enabled: true}
  tmp: {enabled: true, min_age_hours: 6, pytest_keep: 3, postgres: true,
        basetemp_roots: [], basetemp_idle_hours: 24}   # pytest --basetemp dirs; opt-in
  xcode: {enabled: true, min_idle_days: 2}      # macOS only
  lowdisk: {enabled: true, min_free_gb: 15}     # macOS only
  ai_sync: {enabled: true, max_age_days: 7, keep: 20}
  docker: {enabled: true, min_age_hours: 1, volume_min_age_hours: 24, builder_prune: false, builder_keep_storage: 5GB, image_prune: false}
  rebuildable: []        # extra ignored dir name patterns a worktree may hold (on top of the built-in list above)
```

The config is parsed strictly: opt-outs must be real booleans (`docker: false` and `docker: {enabled: false}` both work; `"false"` or a malformed value does not). An unreadable file or any invalid value disables the destructive jobs and reports status `config_unreadable` instead of reading it as "enabled"; `pr_source` must be `gh` or `git`.

Opt out: `enabled: false` in the user config file (the timers read exactly that file; `HERDR_DISK_HYGIENE=0` only affects interactive runs, a shell export never reaches launchd/systemd), `scripts/install.sh --no-disk-hygiene` /
`HERDR_INSTALL_DISK_HYGIENE=0`, or `scripts/install-disk-hygiene.sh uninstall`. The last JSON report
is in `<state>/disk-hygiene.json`.

## Install and roll out

```
scripts/install-disk-hygiene.sh install            # systemd user timers (Linux) / LaunchAgents (macOS)
scripts/install-disk-hygiene.sh status
herdr-eng disk-hygiene run --dry-run --json        # preview what would be removed
```

Both job installers (this one and `install-handoff-reap.sh`) write `HERDR_ENG` into the job: an explicit
`HERDR_ENG`, else the first of `~/.local/bin/herdr-eng`, `herdr-eng` on `PATH` and `<repo>/.venv/bin/herdr-eng`
that actually runs. A binary that cannot run is refused. Re-run the installers to move existing jobs onto the
wrapper below. Reinstall `herdr-eng` before setting `finished_roots`: an older installed copy does not know the
key and disables the destructive jobs (`config_unreadable`).

### When a job fails

Every scheduled job (and the handoff-reap job) runs through
`~/.local/share/herdr-engineering/bin/herdr-job-run`, a POSIX sh copy of `scripts/herdr-job-run` that needs
neither a checkout nor a venv. On a nonzero exit, which includes a run in which any job reports `status: error`, it writes `<state>/job-failures/<job>.failed` (job, time, exit
code) and on macOS shows a notification, at most once a day per job; the next successful run removes the
marker. `herdr-eng disk-hygiene status` lists the markers under `job_failures`. `HERDR_JOB_NOTIFY=0` turns
notifications off. A job the service manager stops (systemd `TimeoutStartSec`, `launchctl bootout`, shutdown) is
recorded as `exit=143`. Not covered: a failure to start the wrapper itself (deleted file), and a job that hangs
where nothing stops it (launchd has no run-time limit).

## Threat model

Cleanup must never delete live or unpushed work by accident, and it must resist other local users (a planted symlink or a foreign `claude-<uid>` directory). An agent running as the same uid that tampers with environment variables, `PATH` or its own files (`sessions/*.json`, config) is out of scope: such an agent can already `rm` anything.

## Strictness and exit codes

- Every git call runs through the hardened `scratch_safety.git` runner: `GIT_*` stripped, no fsmonitor or hooks, output read as exact bytes (`status -z`, so odd file names are never quoted or altered). Repository-controlled config (a cloned repo is untrusted) cannot change what a check sees, for example `status.showUntrackedFiles=no` cannot hide ignored files. The user's own environment applies (`HOME`, `XDG_CONFIG_HOME`, global config, `core.excludesFile` including a missing file, which git treats as empty), so a file counts as ignored or untracked exactly as the user's `git status` says. List a file under `rebuildable` to let a worktree containing it be removed.
- OS junk is built in: `.DS_Store`, `._*`, `Thumbs.db`, `desktop.ini` and Finder's `Icon\r` are disposable whether untracked or ignored, never make a tree dirty, and are deleted just before `git worktree remove`. Only regular files count: a junk-named directory (it may be a nested repository) or symlink is judged like any other entry. Any other untracked file still makes the tree dirty.
- Never list IDE directories (`.idea/`, `.vscode/`) under `rebuildable`: they hold state that cannot be rebuilt, for example IntelliJ shelved changes in `.idea/shelf/`. Name only rebuildable output.
- Ignored files are judged with `--ignored=matching`: a file inside a directory that is not itself ignored (`dist/prod.env` under `*.env`) is never rebuildable because of the directory's name.
- Deletion roots come from fixed system locations and the user's config. The agent scratch root is `claude-<uid>` under `$CLAUDE_CODE_TMPDIR` (`/tmp` when unset), resolved to its real path, and the variable is honoured only when its fully resolved path (no `..`, no symlinked component) is an absolute, user-owned, real directory strictly inside one of the fixed temp roots; otherwise it is ignored with a warning. A `claude-<uid>` that is a symlink or owned by someone else is never a root: it is dropped with a warning. A planted `claude-<uid>` still counts as a guard root (it can only refuse more). `$TMPDIR` is never consulted. The scratch rule covers `claude-<uid>` under every fixed temp root plus the env-derived root.
- In the `/proc` fallback (no `lsof`), zombies and vanished processes are skipped, while a zombie thread-group leader with live threads is inspected through its threads. When an ancestor exits mid-walk the walk is repeated once, and a retry that finds no Herdr (the process was reparented to init) is unverifiable and fails closed; only a starting pid that is itself gone counts as not managed. This reparent rule is not covered by a test: the race (an ancestor exiting between two reads) cannot be produced deterministically with real processes.
- `disk_hygiene.roots` must be a list of absolute paths (`~` allowed); anything else fails closed, on the CLI as in the reaper.
- `--merged-ok` and the reaper accept only a MERGED PR (or patch-merged commits); the dirty/hidden-index/ignored-name checks run before the PR lookup (a worktree that cannot be removed never costs a network call), and the full re-check (HEAD, dirty, hidden index, and the nested-repository walk of rebuildable directories, which runs only here) runs once after it, right before removal.
- The installed launchd/systemd units carry `XDG_CONFIG_HOME`, `GIT_CONFIG_GLOBAL` and `CLAUDE_CONFIG_DIR` when they are set at install time (a shell export never reaches the timers otherwise), so the reaper's git reads the same config and ignore file as yours and it finds your Claude sessions. Re-run the installer after changing one. The git runner strips only the variables that would redirect the repository, index or object store (`GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, ...); `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM` and `GIT_CONFIG_NOSYSTEM` apply.
- A session is live when its transcript is recent (1 h) or a running Claude process belongs to it (`sessions/<pid>.json` with a live pid whose start time matches), so a session left open over a weekend is refused. Transcripts and session files are read from `~/.claude`, the caller's `$CLAUDE_CONFIG_DIR` (when set; unreadable means refuse) and the `CLAUDE_CONFIG_DIR` of every running `claude` process of this uid (all accounts share `/tmp/claude-<uid>`; read exactly: NUL-split `/proc/<pid>/environ` on Linux, `sysctl KERN_PROCARGS2` on macOS; a process without `CLAUDE_CONFIG_DIR` uses its own `HOME` (else the passwd home) plus `/.claude`). If the environment of a running `claude` process cannot be read or parsed (for example a SIP-protected binary), every session target is refused as `live_session_unknown`. The own, live and 48 h `session_recent` refusals apply to every session between the target and the outermost `claude-<uid>`, not only the innermost. A `.keep` in any ancestor up to the outermost `claude-<uid>` protects a nested session too.
- An own session needs the ancestor's `sessions/<pid>.json` to match the running process's start time, so a stale file under a recycled pid is not ours.
- Unknown keys in `disk_hygiene` or any job section (for example `enable: false`), a non-list `rebuildable` and a malformed `docker.builder_keep_storage` fail closed: every destructive job is disabled.
- `disk-hygiene run` and `status` exit 1 and report `config_error` when the config is unreadable or invalid.
- Without `lsof` on Linux the process check falls back to the real `/proc` plus `ps`; with neither it refuses (`in_use`).
