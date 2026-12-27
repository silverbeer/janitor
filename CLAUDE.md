# janitor — `jt`, workstation & platform housekeeping

A Typer CLI for the chores that accumulate across machines: Docker/brew/disk
cleanup, k3s checks, log tailing, secret scanning, and Supabase backup/restore.
Full design: [docs/architecture.md](docs/architecture.md).

## Commands

```bash
uv sync --extra dev              # install (creates .venv with jt + dev tools)
uv run pytest                    # tests + coverage (target ≥ 90%)
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy                      # strict — no untyped defs
```

All four gates run in CI and must pass before merge.

## Installing the CLI you are editing

```bash
cd ~/gitrepos/janitor
uv tool install --force --reinstall --no-cache "janitor-cli[supabase] @ file://$PWD"
```

**Both details matter, and both fail silently.**

`--no-cache` is not optional. Without it uv reinstalls from a cached build and
keeps serving old code — the symptom is `jt` printing error text that no longer
exists in the source.

**`[supabase]` is not optional either.** A bare path argument installs base
dependencies only, and `--force --reinstall` makes that a *downgrade* of a
working install: the extra is removed without a word, and the next
`jt supabase sync-users` dies with `ModuleNotFoundError: No module named
'supabase'`. Keep the extra on every reinstall.

Before debugging "my fix did nothing", confirm what is actually installed:

```bash
grep -rn "<a string you just added>" \
  ~/.local/share/uv/tools/janitor-cli/lib/python*/site-packages/janitor/
```

## Architecture rules (enforce in review)

- **Commands render, services decide.** `commands/*.py` read `ctx.obj`, call a
  service, print with Rich. No subprocess or filesystem logic in a command.
- **Every external command goes through `ShellRunner.run()`**
  ([services/shell.py](src/janitor/services/shell.py)). It is the single mock
  seam, the central `--dry-run` gate (`mutating=True` calls are skipped), and the
  logging point. A service that shells out directly breaks all three.
- **Services return Pydantic models, never raw strings.** Computed logic lives on
  the model (`DiskUsage.percent_used`, `K3sStatus.failed_pods`).
- **Config is `pydantic_settings`** ([config.py](src/janitor/config.py)), read
  from `~/.config/janitor/config.toml` — never a file inside a repo.
- **Secrets are referenced by env-var NAME, never by value.** Config holds
  `prod_db_url_env = "STK_PROD_DATABASE_URL"`; `jt` reads the value at run time.
  A secret in `config.toml` is a bug.
- **Destructive commands confirm** via `utils/prompt.confirm` and honour
  `--yes`. Anything that targets a database also needs a loopback guard proving
  the target is local (see `restore_from_prod`).
- Tests inject `FakeRunner` from `tests/conftest.py` and stub output by command
  prefix. No test spawns a real subprocess.

### Config paths: use `ExpandedPath`, never bare `Path`

`~` in a TOML value does not expand on its own — `Path("~/gitrepos").is_dir()` is
always `False`, and `discover()` skips missing directories in silence, so the
symptom is a confident "no projects found" while the project sits right there.

`config.py` solves this once, at parse time:

```python
ExpandedPath = Annotated[Path, AfterValidator(lambda p: p.expanduser())]
```

**Any new path-shaped config field must use `ExpandedPath`** (or
`list[ExpandedPath]`), not `Path`. Do not add another use-site `.expanduser()` —
that is the pattern this replaced.

### First rule when `jt` misbehaves: check what is installed

If `jt` prints an error whose wording is not in the source you are reading, or a
fixed bug appears to still be present, your installed copy or your checkout is
stale. Both happened on 2026-08-01: a checkout two commits behind `origin/main`
produced a "bug report" for something already fixed in #14.

```bash
cd ~/gitrepos/janitor && git fetch origin && git status -sb
uv tool install --force --reinstall --no-cache "janitor-cli[supabase] @ file://$PWD"
```

Verify the source before diagnosing the behaviour.

## Disk scans: what a size means

`jt disk` sizes are **allocated** bytes (`st_blocks * 512`), hardlinks counted
once, and scans **never cross a mount** (`st_dev` check, like `du -x`). All
three matter on macOS, and all three were wrong before SB-1371:

- `Docker.raw` is sparse — apparent 228 GB, allocated 23 GB.
- `~/Library/Developer/CoreDevice/DeviceFS` is an FSKit mount of an attached
  **iPhone**, not Xcode cache. It looked like 30 GB of local files. **Never
  `rm` under it** — that deletes on the phone. Check `mount` before deleting
  anything a scan surfaced.
- `~/.cache/uv` is full of hardlinks; summing them double-counts.

Cross-check a surprising number with `du -sxh <path>` before acting on it.

**Rust `target/` dirs (SB-2064).** Cargo never garbage-collects `target/`;
each toolchain or GPUI bump leaves the old build behind (mt-dt hit 46 GB).
`reclaim` and `jt doctor` check `disk.cargo_roots` (default `~/gitrepos`) and
their immediate children — only a `target` beside a `Cargo.toml` counts.
`jt disk cargo-clean` runs `cargo clean --manifest-path` per repo over
`cargo_clean_min_gb`; doctor warns above `cargo_warn_gb` (0 disables).

## Supabase: prod → local

The full guide is [docs/supabase-guide.md](docs/supabase-guide.md). The short
version, and the parts that are easy to get wrong:

```bash
source ~/.config/janitor/stk.env          # exports STK_PROD_DATABASE_URL etc.
jt supabase restore-from-prod stk         # resets local, loads prod, syncs users
```

- `restore-from-prod` brings **data**; `sync-users` brings **logins**. A project
  with `post_restore_cmd` (STK has one) chains both, so one command is enough.
- **Use the pooler URL, not the direct host.** `db.<ref>.supabase.co` publishes
  only an AAAA record; on an IPv4-only network it is unreachable and `pg_dump`
  fails with "No route to host". The pooler has A records. Username must be
  `postgres.<ref>`, port 6543.
- **REST fallback:** if the pooler rejects the tenant,
  `~/gitrepos/myrunstreak.run/scripts/restore_prod_to_local.sh` does the same job
  over HTTPS. It is STK-specific and slower; prefer `jt`. If the pooler turns out
  to be permanently unavailable, that transport belongs in janitor (SB-406,
  SB-516).
- Both paths need 1Password (`op`) for secrets, which requires biometric auth —
  **they cannot run in a non-interactive agent shell.** Ask the user to run them.

## Adding a project to `jt supabase`

Config only, no code. In `~/.config/janitor/config.toml`:

```toml
[supabase.projects.<key>]
path            = "/absolute/path/to/repo"   # NOT ~ — see the trap above
local_db_url    = "postgresql://postgres:postgres@127.0.0.1:54322/postgres"
prod_db_url_env = "<KEY>_PROD_DATABASE_URL"  # env var NAME
data_schemas    = ["public"]
```

The config key is what every command takes (`jt supabase backup <key>`), so it
can differ from the folder name — that is why `path` exists.

## Alerts: `--notify` and sb-notify

`jt doctor --notify` and `jt k3s maintain --notify` run `sb-notify send`
(through `ShellRunner`, source `jt`). jt never talks to Slack: sb-notify's own
config (`~/.config/sb-notify/config.toml`) picks the channel, drops repeats and
holds overnight alerts. A failed send prints a line and **never** changes the
exit code — the alert path must not break the job it reports on.

- `jt doctor schedule install` runs `jt doctor --notify` every 4 h (launchd
  `StartInterval`). One event per WARN/ERROR row; UNKNOWN and OK stay quiet. The
  dedupe key includes the status, so warn → error is news and a standing warning
  is not.
- `jt k3s schedule install` now passes `--notify`: `info` on success, `error` on
  any failure or crash. Re-run it after upgrading jt so the plist picks that up.
- `jt docker schedule install` runs `jt --yes docker maintain --notify` daily
  at 04:30 (`docker.schedule_daily = false` for weekly): superseded tags, then
  the safe prune. **Never volumes**: an unused volume can be another project's
  local Supabase database. Build cache goes by age
  (`docker.build_cache_max_age_hours`, default 24): `builder prune --all
  --filter until=…`, because a plain `builder prune` only takes dangling cache
  (SB-2279). Weekly with a 168 h age lost to one busy build day, ~30 GB (SB-2305).
  `jt doctor` warns when Docker's build cache passes `docker.build_cache_warn_gb`
  (default 15).
- **Message layout** lives in `services/notify_format.py` (SB-2331): jt writes
  Telegram-subset HTML (`<b>` first line = Slack header, `<hr>` = divider) and
  passes it as `--message`; sb-notify converts it per platform. Needs sb-notify
  ≥ 0.9; an older one exits 2 on the new flags and jt resends the alert plain.
- **Linear tickets** (`services/linear.py`, SB-2333): for a warn/error alert jt
  FILES the issue itself through Linear's GraphQL API (key from `op read
  [notify] linear_key_ref`, default `op://agents/linear_api_key/password`) and
  the alert carries a `🎫 Linear: SB-N` line plus an `Open SB-N` button (and the
  link in `--body`). One ticket per `kind` + host while it is open — NOT per
  dedupe key, which holds the level, so warn → error reuses it; a completed or
  canceled ticket lets the next alert file anew. State: `linear_state_file`
  (`~/.janitor/state/linear-tickets.json`). Any failure (no key, Linear down) is
  logged and the alert goes out with SB-2331's pre-filled "Create Linear ticket"
  link instead; an outage while checking an open ticket never files a duplicate.
  `linear_file = false` = link only; `linear_team = ""` = no tickets at all.
  Slack incoming webhooks return no message ts, so a thread reply is impossible:
  the link lives in the message. Tests: an autouse fixture refuses the network.
- **Secrets:** launchd jobs never load `~/.zshenv`, so there is no 1Password
  token in their environment. `[notify] secret_refs` maps an env var NAME to an
  `op://` reference; jt resolves it with `op read` at send time (using
  `op_token_file` when `OP_SERVICE_ACCOUNT_TOKEN` is unset) and passes it only in
  sb-notify's environment. Never put a webhook in a plist or in `config.toml`.

```toml
[notify]
host          = "mac-mini"                      # the hostname is often just "Mac"
op_token_file = "~/.config/op/agent-token"
secret_refs   = { SB_NOTIFY_SLACK_ALERTS_WEBHOOK = "op://agents/sb-notify/slack-alerts-webhook" }
```

A job that never starts (machine off, launchd broken) cannot report itself;
the doctor schedule catches a stale `k3s upkeep` only while the machine is up.

## `jt git` — branch and worktree hygiene

Full rules and diagrams: [docs/git-hygiene.md](docs/git-hygiene.md).

- The decision is two pure functions in `services/git.py`
  (`classify_branch`, `classify_worktree`). **Any change to them needs a test in
  `tests/test_services_git.py` proving nothing with unsaved work becomes PRUNE.**
- PR state comes from one `gh pr list --state all` per repo — never infer
  "merged" from `git branch --merged` (squash merges never look merged).
- A scan error (fetch, gh) blocks pruning that whole repo. Keep it that way.
- The schedule is a LaunchAgent in the GUI domain so `gh` can reach the
  keychain. `jt git schedule install` regenerates the plist; never hand-edit it.
