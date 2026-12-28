---
name: cryosparc-csctl
description: Operate CryoSPARC v5.1 from the command line using the generic, config-driven `csctl` CLI toolkit and `~/.config/csctl/config.toml`.
---

# `csctl` Agent Guide

Prefer `csctl` subcommands over ad-hoc inline Python scripts. All instance URLs, SSH hosts, storage routing, microscope presets, optional workflow defaults, notification settings, and language (`[ui] lang = "en" | "zh"`) live in `~/.config/csctl/config.toml` (never hardcode secrets or private hosts in scripts or replies).

## 1. Setup, Auth & Health Check
- If not authenticated yet, run `csctl login --url <url>` (defaults to 365 days; max 365 days via `--days`) to cache a session token via `cryosparc-tools`.
- If `~/.config/csctl/config.toml` does not exist, run `csctl init`, populate `config.toml` (`chmod 0600` on POSIX), and verify with `csctl doctor` (reports cached token expiry and supports both SSH+API and API-only lanes).
- Before submitting compute jobs, run `csctl gpu [--data-path <path>]` to inspect free GPUs and recommended lane allocation.

## 2. 0-Token Event-Driven Monitoring
- **Avoid polling CryoSPARC with short LLM timers.**
- Run `csctl watch <P> <J1,J2,...> [--workspace <W>] [--manual-jobs <J>] [--heartbeat <sec>] [--lang en|zh]` (or `csctl watch-copy --dir <dir> --expected <N> --microscope <preset>`) as a non-daemon background command.
- It prevents idle sleep cross-platform (`caffeinate` / `SetThreadExecutionState` / `systemd-inhibit`), performs progress-based stall detection (never interrupts progressing long jobs), sends idempotent notifications when configured, and updates `~/.config/csctl/state/<P>_status.md`.
- Pass `--max-wait <sec>` for bounded blocking checks.

## 3. Watcher Exit Codes
- `0`: All watched jobs completed, or an interactive job entered `waiting` (`manual=true` triggers notification if configured).
- `2`: `job_failed` — inspect logs (`csctl job logs <P> <J> --raw`) and diagnose before alerting the user.
- `3`: `stalled` / `queued_resources` / `copy_stalled` — inspect GPU/SSH/I/O state (or re-route lane / reduce GPU count when queued for resources) before alerting the user.
- `4`: `unreachable` — API or SSH unreachable across retries.
- `5`: `max_wait_reached` — bounded wait elapsed while jobs remain active.
- `130`: Stopped by signal.

## 4. CLI Subcommands
- Projects & workspaces: `csctl projects {list,create}`, `csctl workspaces {list,create}`
- Job inspection & schemas: `csctl status <P> [J1,J2,...]`, `csctl job info <P> <J>`, `csctl job logs <P> <J> [--raw] [--tail N] [--level error]`, `csctl job types [--category <cat>]`, `csctl job spec <type>`
- Job lifecycle (all support `--dry-run`): `csctl job {kill,clear,restart,clone,clone-chain,queue,set-final,clear-intermediate,apply-blueprint}`
- Workflows & blueprints: `csctl workflows list`, `csctl blueprints list [--job-type <type>]`
- Arbitrary job submission: `csctl submit job <P> <W> --type <type> --in slot=J:out[,J2:out] [--slot slot=in:out] [--param k=v] [--lane <lane>] [--gpus 0,1] [--oversubscribe] [--dry-run]`
- Pipeline builders (all support `--dry-run`): `csctl project-init <P>`, `csctl submit {preproc,template-pick,abinit-round,reextract,class2d,nu,rebalance,global-ctf,exp-split,rbmc,local} <P> <W> ...`
- Interactive helpers: `csctl curate {summary,apply} <P> <J> ...`, `csctl inspect summary <P> <J> [--n-mics N] [--stats-mics N] [--ncc-min F] [--power-mins A,B,C] [--power-max F]`, `csctl inspect apply <P> <J> ...`
- Evaluation: `csctl eval abinit <P> <J1,J2,...> [--ref <J:class|P:J:class>] [--out-dir <dir>]`, `csctl eval nu <P> <J1,J2,...>`
- Read-only export & reporting: `csctl export <P> [--workspace <W>] [--final <J1,J2>] [--final-only] [--include-siblings] [--figures-dir <dir>] [--redact-paths] [--format md|json] [--out <file>]` (see `docs/agent-methodology.md` for distilling reusable methodologies and drafting CNS-style Methods / Table 1 / flowcharts)
- Notifications: `csctl notify --title <T> --body <B>`

## 5. Safety & Privacy
- Always run `--dry-run` before queueing non-standard jobs or destructive lifecycle commands.
- Keep `config.toml` and `state/` out of public repositories; `csctl doctor` and notification helpers mask sensitive tokens and URLs automatically.
