**English** | [简体中文](./README.zh-CN.md)

# csctl — Cross-Platform CryoSPARC v5.1 CLI Toolkit

`csctl` is a **generic, config-driven** command-line toolkit for CryoSPARC v5.1 (macOS / Linux / Windows 10+, Python 3.12+, built on `cryosparc-tools~=5.1.0`), designed for both terminal users and AI agents:

- **0-token event-driven monitoring**: `csctl watch` and `csctl watch-copy` poll CryoSPARC APIs and remote directory snapshots in the background with progress-based stall detection (never interrupting progressing long jobs), cross-platform sleep prevention (`caffeinate` / `SetThreadExecutionState` / `systemd-inhibit`), and idempotent notifications (`bark` / `webhook` / `none`).
- **Full CryoSPARC v5.1 CLI coverage**: Built-in pipeline builders with `--dry-run`, arbitrary job submission (`csctl submit job`), project/workspace management, job inspection/logs/specs/lifecycle commands, and v5 workflows & blueprints discovery.
- **Read-only project export & AI methodology workflow**: `csctl export` dumps a high-signal DAG with non-default parameter diffs, FSC/B-factor/cFAR/local-resolution stats, CNS Table 1 facts, and optional plot assets (PDF/PNG/TXT) — ready for AI agents to learn reusable methodologies or draft *Cell*/*Nature*/*Science*-style Methods and flowcharts.
- **API-only or SSH+API cluster support**: Works without SSH for GPU visibility, `doctor`, and movie path discovery (via native `find_nodes()` and `browse_files()` APIs), while optionally using SSH for live `nvidia-smi` telemetry and remote evaluation montages.
- **External config & secret masking**: No lab hosts, credentials, or personal presets live in this repository. Everything is read from `~/.config/csctl/config.toml` (`chmod 0600` on POSIX), and tokens/URLs are redacted automatically.
- **i18n**: English (`en`) by default; Simplified Chinese (`zh`) is supported via `--lang`, `CSCTL_LANG`, or `[ui].lang` in `config.toml`.

---

## Setup with an AI Agent (Recommended)

Paste this into your AI agent (Antigravity, Codex, Claude Code, Cursor, etc.):

```text
Please read https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-setup.md and help me install and configure csctl.
```

If you already cloned this repository, point your agent to [`docs/agent-setup.md`](./docs/agent-setup.md).

## Learn Methodology & Draft Paper Methods with an AI Agent

Distill a reusable processing methodology from an existing project or external case, or draft CNS-style Methods, Table 1 statistics, and processing flowcharts from a completed lineage:

```text
Please read https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-methodology.md and learn a reusable CryoSPARC processing methodology from project <P1> (or this paper/case).
```

```text
Please read https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-methodology.md and run csctl export on <P1> (--final <J_FINAL> --include-siblings --figures-dir ./paper_figs --redact-paths) to draft Methods, Table 1, and a processing flowchart.
```

See [`docs/agent-methodology.md`](./docs/agent-methodology.md) for the full playbook.

## Manual Installation & Setup

### 1. Install

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/):

```bash
# Option 1: editable install from clone
git clone https://github.com/Jaaayden/csctl.git
uv tool install --editable ./csctl

# Option 2: install directly from GitHub
uv tool install git+https://github.com/Jaaayden/csctl.git

csctl --version
```

### 2. Authenticate

Cache your CryoSPARC session using the native `cryosparc-tools` login flow (defaults to 365 days; override with `--days`, no plaintext password needed in `config.toml`):

```bash
csctl login --url http://cryosparc.example.local:39000
```

### 3. Configure & Verify

1. Generate a starter config (`chmod 0700` dir, `0600` file on POSIX):
   ```bash
   csctl init
   ```
2. Edit `~/.config/csctl/config.toml`:
   - **`[instance]`**: `base_url` (leave `email`/`password`/`license` empty when using `csctl login`).
   - **`[scheduler]` & `[[lanes]]`**: lane names, optional `ssh_host` (leave empty for API-only mode), optional `remote_python`, `local_paths`/`shared_paths`/`shared_priority`, `disabled_lanes`, GPU defaults, and memory cache size.
   - **`[microscopes.<name>]`**: movie/gain extensions, exclude patterns, `psize_A`, `accel_kv`, `cs_mm`, `total_dose_e_per_A2`.
   - **`[defaults]` / `[class2d_presets.<name>]` / `[gpu_sharing]`**: optional overrides; unset values keep CryoSPARC native defaults (see [`src/csctl/config.py`](./src/csctl/config.py)).
   - **`[notify]`**: `bark`, `webhook`, or `none`. Never commit secrets or trigger unsolicited test notifications.
   - **`[ui]`**: `lang = "en"` (default) or `"zh"`.
3. Verify connectivity (read-only):
   ```bash
   csctl doctor
   csctl gpu
   ```
4. Optionally copy or symlink [`SKILL.md`](./SKILL.md) into your AI agent's skills directory.

> Never commit `~/.config/csctl/config.toml` to a public repository (`csctl doctor` and notification errors redact secrets automatically). To sync across machines, store it in a **private** config repo and symlink it to `~/.config/csctl/config.toml`.

## Command Reference

| Category | Examples |
| :--- | :--- |
| Setup & health | `csctl init` / `csctl login [--days 365]` / `csctl doctor` (shows token expiry) / `csctl gpu [--data-path /path]` |
| Projects & workspaces | `csctl projects list` / `csctl projects create --parent-path /data --title Demo` / `csctl workspaces list P1` / `csctl workspaces create P1 --title Work` |
| Jobs (inspect & lifecycle) | `csctl job info P1 J5` / `csctl job logs P1 J5 [--raw] [--tail 50]` / `csctl job types [--category reconstruction]` / `csctl job spec homo_abinit` / `csctl job {kill,clear,restart,clone,clone-chain,queue,set-final,clear-intermediate,apply-blueprint} ... --dry-run` |
| Workflows & blueprints | `csctl workflows list` / `csctl blueprints list [--job-type class_2D_new]` |
| Status & watchers | `csctl status P1 [J1,J2]` / `csctl watch P1 J1,J2 --workspace W1 [--max-wait <sec>]` / `csctl watch-copy --dir /path/to/movies --expected 1000 --microscope default` |
| Arbitrary job submit | `csctl submit job P1 W1 --type hetero_refine --in particles=J1:particles --in volume=J2:volume,J3:volume --param refine_num_classes=3 --dry-run` |
| Pipeline builders | `csctl project-init P1` / `csctl submit {preproc,template-pick,abinit-round,reextract,class2d,nu,rebalance,global-ctf,exp-split,rbmc,local} P1 W1 ... --dry-run` |
| Interactive helpers | `csctl curate {summary,apply} P1 J5 ...` / `csctl inspect {summary,apply} P1 J8 ...` |
| Evaluation | `csctl eval abinit P1 J12,J13 [--ref J11:0]` / `csctl eval nu P1 J20,J21` |
| Export & reporting | `csctl export P1 [--workspace W1] [--final J50 --include-siblings] [--figures-dir ./figs] [--redact-paths] [--out report.md]` |

Every mutating `submit`, `projects create`, `workspaces create`, and `job` command supports `--dry-run`. Run `csctl <cmd> --help` for full flags.
