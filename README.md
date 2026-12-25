<div align="center">

# csctl

**Cross-platform, config-driven CryoSPARC v5.1 CLI toolkit for humans and AI agents.**

[![Python 3.12+][badge-python]][link-pyproject]
[![CryoSPARC v5.1][badge-cryosparc]][link-cryosparc-tools]
[![Platform: macOS | Linux | Windows][badge-platform]](#manual-installation--quick-start)
[![License: MITNC-1.1][badge-license]](./LICENSE)

**English** | [简体中文](./README.zh-CN.md)

[Why csctl](#why-csctl) · [Workflow & Examples](#architecture--examples) · [AI Agent Setup](#setup-with-an-ai-agent-recommended) · [Install](#manual-installation--quick-start) · [Commands](#command-reference) · [Privacy](#privacy-security--data-transparency) · [FAQ](#faq--troubleshooting) · [License](#license)

</div>

---

## Why csctl

`csctl` wraps `cryosparc-tools~=5.1.0` into a standalone, **generic, external-config-driven** CLI (macOS / Linux / Windows 10+, Python 3.12+) so you can monitor, script, and export CryoSPARC v5.1 workflows without ad-hoc inline Python or hardcoded lab secrets.

- **0-token event-driven monitoring**: `csctl watch` and `csctl watch-copy` poll CryoSPARC APIs and remote directory snapshots locally with progress-based stall detection (never interrupting progressing long jobs), optional unlimited retry with backoff (`--max-net-errors 0`), cross-platform idle sleep prevention (`caffeinate` / `SetThreadExecutionState` / `systemd-inhibit`), and idempotent notifications (`bark` / `webhook` / `none`).
- **Full CryoSPARC v5.1 CLI coverage**: Built-in pipeline builders, arbitrary job submission (`csctl submit job`), project/workspace management, job inspection/logs/specs/lifecycle commands, and v5 workflows & blueprints discovery — all mutating commands support `--dry-run`.
- **Read-only project export & AI methodology workflow**: `csctl export` dumps a high-signal DAG with non-default parameter diffs, FSC/B-factor/cFAR/local-resolution stats, CNS Table 1 facts, and optional plot assets (PDF/PNG/TXT) — ready for AI agents to distill reusable methodologies or draft *Cell*/*Nature*/*Science*-style Methods and flowcharts.
- **API-only or SSH+API cluster modes**: Works with zero SSH setup via native `find_nodes()` and `browse_files()` APIs, or pairs with SSH for live `nvidia-smi` telemetry, movie copy watching, and remote evaluation montages.
- **External config & automatic secret masking**: No lab hosts, credentials, or personal presets live in this repository. Everything is read from `~/.config/csctl/config.toml` (`0600` on POSIX), and tokens/URLs are masked automatically.
- **Built-in i18n**: English (`en`) by default; Simplified Chinese (`zh`) is supported via `--lang`, `CSCTL_LANG`, or `[ui].lang`.

### API-only vs. SSH+API Mode

| Capability | API-only (`ssh_host = ""`) | SSH+API (`ssh_host = "user@host"`) |
| :--- | :---: | :---: |
| `doctor`, `projects`, `workspaces`, `job`, `submit`, `status` | Yes | Yes |
| `gpu` visibility | Yes (`find_nodes()` + active jobs) | Yes (live `nvidia-smi` telemetry) |
| `watch` (0-token job monitor + sleep prevention) | Yes | Yes |
| `curate`, `eval nu`, `export` (incl. `--figures-dir`) | Yes | Yes |
| `watch-copy` (remote directory snapshot monitor) | — | Yes |
| `inspect summary`, remote `eval abinit` montages | — | Yes (`remote_python` required) |

## Architecture & Examples

### 0-Token Event-Driven Monitoring Flow

```mermaid
flowchart LR
    U["Human or AI Agent"]
    subgraph Local["Local Runtime (0 LLM Tokens)"]
        W["Local Watcher Process"]
        A["Keep Awake (caffeinate / Win32 / systemd-inhibit)"]
        S["Atomic State Store (~/.config/csctl/state/)"]
        P["Progress & Stall Check (backoff retry)"]
        W --> A
        W --> S
        W --> P
    end
    U -->|"csctl watch / watch-copy"| W
    P -->|"CryoSPARC v5.1 API"| CS["CryoSPARC Server"]
    P -.->|"Optional SSH (BatchMode=yes)"| GPU["Compute Lanes"]
    P -->|"Idempotent, masked"| N["Notify (bark / webhook / none)"]
    W -->|"Exit code (0 / 2 / 3 / 4 / 5 / 130)"| U
```

### Example Output: `--dry-run` Job Plan

Actual output produced by running `csctl` against the repository's public [`config.example.toml`](./config.example.toml) (no live server required):

```console
$ csctl --config ./config.example.toml submit job P1 W1 --type hetero_refine \
    --in particles=J1:particles --in volume=J2:volume,J3:volume \
    --param refine_num_classes=3 --dry-run
{
  "dry_run": true,
  "project": "P1",
  "workspace": "W1",
  "jobs": [
    {
      "alias": "job",
      "type": "hetero_refine",
      "title": "hetero_refine",
      "interactive": false,
      "lane": null,
      "target_gpus": null,
      "connections": {
        "particles": ["J1", "particles"],
        "volume": [["J2", "volume"], ["J3", "volume"]]
      },
      "slots_override": {},
      "params": {
        "refine_num_classes": 3
      }
    }
  ]
}
```

### Example Output: `csctl doctor` (Synthetic, Redacted)

Illustrative synthetic output matching the formatter in [`src/csctl/cli.py`](./src/csctl/cli.py) (placeholder hosts and values; not captured from a live lab cluster):

```console
$ csctl doctor
csctl 0.1.0 doctor | ok=True
- config: ~/.config/csctl/config.toml (lang=en)
- api: OK (['gpu-node-1', 'api-node'])
- auth: token expires in 364.9d (2027-12-24)
- notify: bark group=CryoSPARC (https://api.day.app/***MASKED***)
- microscopes: default
- lane gpu-node-1: 2/4 free | py=OK
- lane api-node: 1/2 free | mode=api-only
```

## Setup with an AI Agent (Recommended)

Paste this into your AI agent (Antigravity, Codex, Cursor, etc.):

```text
Please read https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-setup.md and help me install and configure csctl.
```

If you already cloned this repository, point your agent to [`docs/agent-setup.md`](./docs/agent-setup.md). All read-only commands also support `--json` for structured agent parsing, and [`SKILL.md`](./SKILL.md) can be copied or symlinked into your agent's skills directory.

## Learn Methodology & Draft Paper Methods with an AI Agent

Distill a reusable processing methodology from an existing project or external case, or draft CNS-style Methods, Table 1 statistics, and processing flowcharts from a completed lineage:

```text
Please read https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-methodology.md and learn a reusable CryoSPARC processing methodology from project <P1> (or this paper/case).
```

```text
Please read https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-methodology.md and run csctl export on <P1> (--final <J_FINAL> --include-siblings --figures-dir ./paper_figs --redact-paths) to draft Methods, Table 1, and a processing flowchart.
```

See [`docs/agent-methodology.md`](./docs/agent-methodology.md) for the full playbook.

## Manual Installation & Quick Start

### Platform Compatibility

| OS | Requirements | Sleep Prevention | Default Config Path |
| :--- | :--- | :--- | :--- |
| macOS | Python 3.12+, [`uv`][link-uv] | `caffeinate -is` | `~/.config/csctl/config.toml` |
| Linux | Python 3.12+, [`uv`][link-uv] | `systemd-inhibit` (if available) | `~/.config/csctl/config.toml` |
| Windows 10+ | Python 3.12+, [`uv`][link-uv] | `SetThreadExecutionState` | `%USERPROFILE%\.config\csctl\config.toml` |

### 1. Install

```bash
# Option 1: install directly from GitHub
uv tool install git+https://github.com/Jaaayden/csctl.git

# Option 2: editable install from clone
git clone https://github.com/Jaaayden/csctl.git
uv tool install --editable ./csctl

csctl --version
```

### 2. Authenticate

Cache your CryoSPARC session using the native `cryosparc-tools` login flow (defaults to 365 days; override with `--days`, no plaintext password needed in `config.toml`):

```bash
csctl login --url http://cryosparc.example.local:39000
```

### 3. Configure & Verify

1. Generate a starter config (`0700` dir, `0600` file on POSIX):
   ```bash
   csctl init
   ```
2. Edit `~/.config/csctl/config.toml` (see section breakdown below or [`config.example.toml`](./config.example.toml)).
3. Run read-only checks:
   ```bash
   csctl doctor
   csctl gpu
   ```
4. Optionally copy or symlink [`SKILL.md`](./SKILL.md) into your AI agent's skills directory.

<details>
<summary><strong>Configuration sections &amp; environment variables</strong></summary>

| Section | Purpose |
| :--- | :--- |
| `[instance]` | `base_url` and API `timeout` (leave `email`/`password`/`license` empty when using `csctl login`). |
| `[scheduler]` & `[[lanes]]` | Lane names, optional `ssh_host` (empty = API-only mode), optional `remote_python`, `local_paths`/`shared_paths`/`shared_priority`, `disabled_lanes`, GPU defaults, and `mem_cache_gb`. |
| `[microscopes.<name>]` | Movie/gain extensions, `exclude_patterns`, `psize_A`, `accel_kv`, `cs_mm`, and `total_dose_e_per_A2`. |
| `[defaults]` / `[class2d_presets.<name>]` / `[gpu_sharing]` | Optional overrides; unset values keep CryoSPARC native defaults (full dataclass schema in [`src/csctl/config.py`](./src/csctl/config.py)). |
| `[notify]` | `provider = "none" \| "bark" \| "webhook"`, `bark_url`, `bark_group`, `webhook_url`, `webhook_headers`. |
| `[watch]` | `poll_interval_sec`, `stall_minutes`, `copy_stall_minutes`, `max_net_errors` (`0` = unlimited retry with backoff), `heartbeat_sec`, and alert toggles. |
| `[ui]` | Output and notification language: `lang = "en"` (default) or `"zh"`. |

**Environment variables:**

- `CSCTL_CONFIG`: Override config file path (same as `--config`).
- `CSCTL_STATE_DIR`: Override state directory (default: `~/.config/csctl/state`).
- `CSCTL_LANG`: Override language (`en` / `zh`); precedence is `--lang` > `CSCTL_LANG` > `[ui].lang` > `en`.

</details>

## Command Reference

Global flags: `--version`, `--config PATH`, `--lang {en,zh}`, `--json`. Run `csctl <cmd> --help` for full options.

<details>
<summary><strong>Full command reference table</strong></summary>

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
| Notifications | `csctl notify --title "Demo" --body "Message"` |

Every mutating `submit`, `projects create`, `workspaces create`, and `job` command supports `--dry-run`.

</details>

<details>
<summary><strong>Watcher exit codes (<code>csctl watch</code> &amp; <code>csctl watch-copy</code>)</strong></summary>

| Exit Code | Meaning |
| :---: | :--- |
| `0` | All watched jobs completed, a manual interactive job entered `waiting`, or `watch-copy` reached stable completion. |
| `2` | `job_failed` — inspect logs via `csctl job logs <P> <J> --raw`. |
| `3` | `stalled` / `copy_stalled` — check GPU, SSH, or I/O activity. |
| `4` | `unreachable` — API or SSH remained unreachable across retries. |
| `5` | `max_wait_reached` — bounded `--max-wait` elapsed while jobs/copies remained active. |
| `130` | Interrupted by signal. |

</details>

## Privacy, Security & Data Transparency

| Area | Details |
| :--- | :--- |
| **Local storage paths** | Config: `~/.config/csctl/config.toml` (override via `CSCTL_CONFIG`). Runtime watcher state & status board: `~/.config/csctl/state/` (`<PROJECT>_state.json`, `<PROJECT>_status.md`; override via `CSCTL_STATE_DIR`). Cached CryoSPARC session: `~/.config/cryosparc-tools/` (managed by `cryosparc-tools`). |
| **Secret protection** | `csctl init` and atomic state writes enforce `0700` (dirs) and `0600` (files) on POSIX. `csctl login` avoids storing plaintext passwords in `config.toml`, and `csctl doctor` reads only token expiry metadata. `mask_secret()` and `mask_url()` automatically redact Bark device keys, Bearer tokens, passwords, licenses, and secret URL paths in `doctor` and notification errors. `csctl export --redact-paths` masks absolute directories. SSH runs with `BatchMode=yes` and strict timeouts. |
| **Network scope & telemetry** | **No telemetry** and no hardcoded lab addresses, credentials, or presets. Outbound requests go only to your configured `[instance].base_url`, optional `[[lanes]].ssh_host` targets, and optional `[notify]` endpoint (`provider = "none"` by default). |

> [!WARNING]
> Never commit `~/.config/csctl/config.toml` or `~/.config/csctl/state/` to a public repository. For multi-device sync, keep `config.toml` in a **private** dotfiles repo and symlink it locally (`chmod 0600`), while leaving `state/` local to each machine.

## Documentation

- [`docs/agent-setup.md`](./docs/agent-setup.md) — Interactive one-pass setup playbook for AI agents.
- [`docs/agent-methodology.md`](./docs/agent-methodology.md) — Distilling reusable methodologies and drafting CNS-style Methods / Table 1 / flowcharts.
- [`SKILL.md`](./SKILL.md) — Drop-in skill sheet for AI agents using `csctl`.
- [`config.example.toml`](./config.example.toml) — Neutral starter configuration template.

## FAQ & Troubleshooting

<details>
<summary><strong>Common troubleshooting table</strong></summary>

| Symptom | Cause / Fix |
| :--- | :--- |
| `csctl: command not found` | Run `uv tool update-shell`, restart your shell, or add `~/.local/bin` (`%USERPROFILE%\.local\bin` on Windows) to `PATH`. |
| `401` / unauthorized / expired session | Re-run `csctl login --url <BASE_URL>` interactively in your terminal (default token lifetime is 365 days). |
| Connection refused / timeout | Check VPN/intranet access, URL scheme (`http://` vs `https://`), and the CryoSPARC port. |
| `SSH FAIL` / `Permission denied` | `csctl` runs SSH with `BatchMode=yes` (no password prompts). Configure SSH key auth / `~/.ssh/config`, or set `ssh_host = ""` for API-only mode. |
| `remote_python_ok: false` | Set `remote_python` on that lane to a Python environment with `numpy`, `scipy`, `matplotlib`, and `PIL` (only needed for remote rendering in `inspect summary` and `eval abinit`). |
| `Lane ... is disabled` | Review `[scheduler].disabled_lanes` in `config.toml`. |
| `api-only` lane shows `lane not found` | Make sure `[[lanes]].name` matches the lane name reported under `cryosparc_api.lanes` in `csctl --json doctor`. |

</details>

<details>
<summary><strong>FAQ</strong></summary>

**Do I need an AI agent to use `csctl`?**
No. Everything is a normal standalone CLI designed equally for terminal users, shell scripts, and AI agents.

**Do I have to configure SSH?**
No. Leaving `ssh_host = ""` enables API-only mode, which supports health checks, GPU visibility via CryoSPARC APIs, job submission, watching, `curate`, `eval nu`, and `export`.

**Will `csctl watch` interrupt a long-running refinement job?**
No. Stall detection tracks actual job progress changes (not wall-clock duration alone), so progressing jobs keep running.

</details>

## Contributing

Bug reports and feature suggestions via GitHub Issues are welcome. Pull requests are also welcome — for larger changes, please open an Issue first to discuss scope and design.

Before opening a PR, run the unit test suite (`pytest` is configured via `[tool.pytest.ini_options]` in [`pyproject.toml`](./pyproject.toml)):

```bash
uv run --with pytest pytest
```

**Security disclosure:** Do not post private CryoSPARC URLs, `config.toml`, tokens, Bark keys, or internal lab paths in public Issues or PRs. Report security issues privately via GitHub Security Advisories (if enabled) or directly to the maintainer.

## Acknowledgements

- [`cryosparc-tools`](https://github.com/cryoem-uoft/cryosparc-tools) (BSD-3-Clause, Structura Biotechnology Inc.) — core CryoSPARC v5.1 Python API client and authentication session caching.
- [`uv`](https://docs.astral.sh/uv/) — recommended fast Python toolchain and global CLI installer (`uv tool install`).
- [`hatchling`](https://hatch.pypa.io/latest/) — Python build backend configured in `pyproject.toml`.
- [`pytest`](https://docs.pytest.org/) — unit test runner configured in `pyproject.toml`.
- OS sleep-prevention primitives: macOS `caffeinate`, Windows `SetThreadExecutionState` (Win32 API via `ctypes`), and Linux `systemd-inhibit`.

## License

Licensed under the [**MIT + No Capture License (`MITNC-1.1`)**](./LICENSE) (`SPDX-License-Identifier: LicenseRef-MITNC-1.1`, source-available — not OSI Open Source). Anyone except an Excluded Party may freely use, copy, modify, distribute, and use this software commercially, provided copyright, license notices, and Section 2 remain intact; AI labs that train on public works while applying asymmetric research restrictions or VIP gating are excluded from license rights and text-and-data-mining uses. Provided "as is", without warranty.

[badge-python]: https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white
[badge-cryosparc]: https://img.shields.io/badge/CryoSPARC-v5.1-0B7285
[badge-platform]: https://img.shields.io/badge/Platform-macOS%20%7C%20Linux%20%7C%20Windows-555555
[badge-license]: https://img.shields.io/badge/License-MITNC--1.1-red.svg
[link-pyproject]: ./pyproject.toml
[link-cryosparc-tools]: https://github.com/cryoem-uoft/cryosparc-tools
[link-uv]: https://docs.astral.sh/uv/
