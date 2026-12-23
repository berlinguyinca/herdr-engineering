# Local secret store

Every host (macOS bigmac and the Linux hosts) keeps secrets as plain files at one fixed path, so people and
agents always know where things are. No encryption, by owner decision (2026-12-09): the contract is a fixed
location plus strict modes.

```
~/.config/herdr-engineering/secrets/<NAME>     directory 0700, file 0600, content = the value
```

`NAME` matches `[A-Z][A-Z0-9_]{1,63}` and is usually the env var it feeds (`GH_TOKEN`,
`METABOLOMICS_LLM_API_KEY`). One trailing newline is stripped on read and write.

Legacy location: `~/.config/herdr-engineering/llm-api-key`. It still works; `herdr-eng secret` and
`read_secret("HERDR_LLM_API_KEY")` read the new path first and fall back to it. Move it with
`herdr-eng secret import HERDR_LLM_API_KEY ~/.config/herdr-engineering/llm-api-key`.

## CLI: `herdr-eng secret`

No subcommand prints a value, on purpose.

| Command | What it does |
| --- | --- |
| `secret dir` | print the directory (created 0700 if missing) |
| `secret path NAME` | print the file path, for tools that take a file; exit 1 `not set: run herdr-eng secret set NAME` if absent |
| `secret set NAME` | value from stdin, or a no-echo prompt on a TTY; never argv; atomic write (temp file in the dir, 0600, fsync, rename); empty refused |
| `secret list [--json]` | name, status, mode, size, age; flags files not 0600 / dir not 0700 (`fix: herdr-eng secret fix-perms`); `missing` = registry name absent on this host, `unregistered` = file not in the registry |
| `secret fix-perms` | chmod dir 0700, files 0600 |
| `secret run --env VAR=NAME [--env NAME] -- cmd args` | exec `cmd` with the env vars set from the files; a missing secret exits 1 and names it |
| `secret check NAME...` | exit 0 if all exist with sane modes, else list what is missing or loose |
| `secret import NAME FILE` | copy a value from an existing file into the store, printing only the byte count |

```
printf %s "$VALUE" | herdr-eng secret set GH_TOKEN          # or run it and type at the hidden prompt
herdr-eng secret run --env GH_TOKEN -- gh api user
herdr-eng secret run --env OPENAI_API_KEY=HERDR_LLM_API_KEY -- some-agent
```

## Registry

`herdr_engineering/secrets_registry.yaml` is git-tracked and holds names only: purpose, env vars fed, consumers, hosts
(`bigmac beast whiteale gose venus hive bender all`, short hostname), `optional`, `external`.
`secret list` and `herdr-eng doctor` compare it with the store for this host. Names: `HERDR_LLM_API_KEY`,
`METABOLOMICS_LLM_API_KEY`, `GH_TOKEN`, `AWS_CREDENTIALS` (documentation only: AWS stays in `~/.aws`, later via
`credential_process`), `HERDR_ENGINEERING_FABRIC_TOKEN`, `HERDR_ASSISTANT_TOKEN`, `HERDR_COLLAB_TOKEN`,
`HERDR_JOIN_TOKEN`, `HERDR_AGENT_OPS_TOKEN`, `HERDR_CP_PG_PASSWORD`, `HERDR_CP_MINIO_PASSWORD`,
`HERDR_MEMORY_DB_PASSWORD`, `FIEHNLAB_ANSIBLE_VAULT_PASS`. To test with another
registry set `HERDR_SECRETS_REGISTRY=<file>`.

## In code

`herdr_engineering.secrets.read_secret(name, env=os.environ)` returns, in order: `env[NAME]`, the file named by
`env[NAME_FILE]`, `~/.config/herdr-engineering/secrets/NAME`, and for `HERDR_LLM_API_KEY` the legacy file.
`secret_path(name)` gives the path. Neither logs a value. Wired in: the fabric token
(`HERDR_ENGINEERING_FABRIC_TOKEN`, after env, `_FILE` and `fabric-token`) and the assistant token
(`HERDR_ASSISTANT_TOKEN`, after env and `_FILE`).

## Rules for agents

- Refer to a secret by NAME. Use `secret run` or `secret path`.
- Never `cat`, `echo`, print, log, paste into a prompt or commit a value, and never put it on a command line.
- Do not read files in the secrets directory with a tool; check existence with `secret check NAME`.
- Missing secret: report the NAME and the fix `herdr-eng secret set NAME`; do not ask for the value in chat.

## Fleet

`ansible/playbooks/site.yml` creates `~/.config/herdr-engineering/secrets` (0700) on every host and sets the
global git identity (`user.name "Gert Wohlgemuth"`, `user.email "berlinguyinca@gmail.com"`, idempotent;
`safe.directory` is not touched). `herdr-eng doctor` has a `secrets` check (modes, registry names missing here).

## Migration

- **pi `models.json`**: replace the literal `apiKey` of provider `metabolomics` with
  `"apiKey": "!cat ~/.config/herdr-engineering/secrets/METABOLOMICS_LLM_API_KEY"`. Pi supports a leading `!`
  command: `dist/core/resolve-config-value.js:66` (`config.startsWith("!")` is a command reference) and
  `:118-126` (runs the rest as a shell command and uses stdout); `docs/models.md:65` documents it for `apiKey`
  and headers ("Commands in `models.json` run at request time and are not cached"). Both files are under
  `@earendil-works/pi-coding-agent`. The shell expands `~`.
- **gh**: `gh auth token` stays with gh. `GH_TOKEN` in the store is optional (`secret run --env GH_TOKEN -- ...`).
- **`~/.fiehnlab-vault-pass`**: `herdr-eng secret import FIEHNLAB_ANSIBLE_VAULT_PASS ~/.fiehnlab-vault-pass`, then
  in `ansible.cfg` set `vault_password_file = ~/.config/herdr-engineering/secrets/FIEHNLAB_ANSIBLE_VAULT_PASS`;
  remove the old file once a playbook run succeeds.
- **Project `.env` files**: `secret import` each value, then start the project with `secret run --env VAR=NAME -- cmd`.

### Fabric control API rollout

The production fabric gateway requires authentication at startup. Before deploying to a new fleet, provision the same high-entropy bearer credential through the trusted secret channel to **every client first**. Include active lease holders outside the default inventory. Use each fleet user's `~/.config/herdr-engineering/fabric-token` with mode 0600. Check for environment overrides. Validate each client's access with the installed FabricClient. Never log the credential.

On the gateway host place the matching value in `~/.config/herdr-engineering/fabric-gateway/token` with mode 0600 in a user-owned 0700 directory. Both the gateway and Herdr Web mount this directory read-only. Replace the file atomically when rotating. A missing credential must be restored before restarting. Verify that unauthenticated GET /list returns 401, unauthenticated GET /healthz stays available and each client's authenticated lease list still works.
