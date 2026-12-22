---
name: cryosparc-csctl
description: Operate CryoSPARC v5.1 from the command line using the generic, config-driven `csctl` CLI toolkit and `~/.config/csctl/config.toml`.
---

# `csctl` Agent Guide

Prefer `csctl` subcommands over ad-hoc inline Python scripts. All instance URLs, SSH hosts, storage routing, microscope presets, optional workflow defaults, and notification settings live in `~/.config/csctl/config.toml` (never hardcode secrets or private hosts in scripts or replies).

## 1. Setup & Health Check
- If `~/.config/csctl/config.toml` does not exist, follow `README.md` to gather the user's environment settings, run `csctl init`, populate `config.toml` (`chmod 0600` on POSIX), and verify with `csctl doctor`.
- Before submitting compute jobs, run `csctl gpu [--data-path <path>]` to inspect clean free GPUs and recommended lane allocation.

## 2. 0-Token Event-Driven Monitoring
- **Avoid polling CryoSPARC with short LLM timers.**
- Run `csctl watch <P> <J1,J2,...> [--workspace <W>] [--manual-jobs <J>] [--heartbeat <sec>]` (or `csctl watch-copy --dir <dir> --expected <N> --microscope <preset>`) as a non-daemon background command.
- It prevents idle sleep cross-platform (`caffeinate` / `SetThreadExecutionState` / `systemd-inhibit`), performs progress-based stall detection (never interrupts progressing long jobs), sends idempotent notifications when configured, and updates `~/.config/csctl/state/<P>_status.md`.
- For agents that prefer bounded blocking checks, pass `--max-wait <sec>`.

## 3. Watcher Exit Codes
- `0`: All watched jobs completed, or an interactive job entered `waiting` (`manual=true` triggers notification if configured).
- `2`: `job_failed` — inspect logs and diagnose before alerting the user.
- `3`: `stalled` / `copy_stalled` — inspect GPU/SSH/I/O state before alerting the user.
- `4`: `unreachable` — API or SSH unreachable across retries.
- `5`: `max_wait_reached` — bounded wait elapsed while jobs remain active.
- `130`: Stopped by signal.

## 4. Generic CLI Subcommands
- Inspection: `csctl status <P> [J1,J2,...]`, `csctl gpu [--data-path <path>] [--max-fast]`, `csctl notify --title <T> --body <B>`
- Project setup: `csctl project-init <P>`
- Job submission (all support `--dry-run` to preview connections and params before queueing):
  - `csctl submit preproc <P> <W> --data-dir <dir> --microscope <preset> [--until ctf|inspect|extract|abinit]`
  - `csctl submit template-pick <P> <W> --micrographs <J:out> (--volume <J:out> | --templates <J:out>) [--diameter <A>] [--no-extract]`
  - `csctl submit abinit-round <P> <W> --particles <J:out[,J2:out]> [--k <K>] [--init-res <A>] [--max-res <A>] [--step <S>] [--splits <N>] [--no-split] [--box-pix <N>] [--pack-per-gpu <M>] [--no-pack]`
  - `csctl submit reextract <P> <W> --micrographs <J:out> --particles <J:out> [--box-size <N>] [--no-dedup] [--no-recenter]`
  - `csctl submit class2d <P> <W> --particles <J:out> [--preset <name>] [--k <K>] [--max-res <A>] [--gpus <N>]`
  - `csctl submit nu <P> <W> --particles <J:out> --volume <J:out> [--init-res <A>] [--online-ctf none|default|full]`
  - `csctl submit rebalance <P> <W> --nu-job <J> --ref-volume <J:out> [--reject-by <field>] [--init-res <A>] [--online-ctf none|default|full]`
  - `csctl submit global-ctf <P> <W> --nu-job <J> --ref-volume <J:out> [--mode anisomag|full|both] [--followup none|nu|recon] [--mask-output <name>] [--recon-bfactor <B>]`
  - `csctl submit exp-split <P> <W> --exposures <J:out>`
  - `csctl submit rbmc <P> <W> --micrographs <J:out> --nu-job <J> [--max-stage 1..4] [--hyperparams-from <J>] [--read-hyperparams <J>] [--h1 <v> --h2 <v> --h3 <v> --h1-scale <s>] [--box-size <N>] [--mask-output <name>] [--mem-cache-gb <GB>]`
  - `csctl submit local <P> <W> --nu-job <J> --mask <J:out> [--mask-in-type mask|map] [--threshold <T>] [--dilation <D>] [--pad <P>] [--rot-extent <deg>] [--shift-extent <A>] [--init-res <A>] [--skip-voltools]`
- Interactive helpers:
  - `csctl curate summary <P> <J>` / `csctl curate apply <P> <J> --threshold <field:min:max> [--max-reject-pct <pct>] [--force]`
  - `csctl inspect summary <P> <J> [--out-dir <dir>] [--n-mics <N>]` / `csctl inspect apply <P> <J> --ncc-min <v> --power-min <v> --power-max <v>`
- Evaluation helpers:
  - `csctl eval abinit <P> <J1,J2,...> [--ref <J:class|P:J:class>] [--out-dir <dir>]` (orthogonal XY/XZ/YZ/MIP JPEG montages, particle counts, optional original/mirror 3D CC with auto-resampling, pairwise 3D CC)
  - `csctl eval nu <P> <J1,J2,...>` (parses all 6 FSC curves from CryoSPARC v5 `.txt` assets plus `Filtered` and `B-factor`)

## 5. Safety & Privacy
- Always run `--dry-run` when verifying non-standard connections or parameters before queueing jobs.
- Keep `config.toml` and `state/` out of public repositories; `csctl doctor` and notification helpers mask sensitive tokens and URLs automatically.
