# `csctl` Interactive Setup Guide for AI Agents

This playbook instructs an AI agent (Antigravity, Codex, Claude Code, Cursor, etc.) on how to install, authenticate, configure, and verify [`csctl`](https://github.com/Jaaayden/csctl) for a new user in **one smooth pass**.

## Agent Rules

- **Respond in the user's language.** Keep CLI flags, TOML keys, and paths verbatim.
- **Minimize back-and-forth.** Auto-discover what you can (OS, `uv`, Python, CryoSPARC lanes) before asking the user, and collect the remaining settings in **one concise message**.
- **Security & privacy:**
  - Never ask the user to paste their CryoSPARC password into chat — have them run `csctl login` directly in their own terminal so the password is read locally and cached by `cryosparc-tools`.
  - Leave `email`, `password`, and `license` empty in `config.toml` when using `csctl login`.
  - Never echo, log, or commit secret values (`bark_url`, `webhook_headers`, tokens, passwords, licenses).
  - Never send unsolicited test notifications (`csctl notify`).
  - Run **read-only** verification only (`doctor`, `gpu`, `projects list`, `status`, `--dry-run`). Do not create, queue, clear, or kill any live CryoSPARC jobs during setup.

---

## Step 1: Check Prerequisites & Install `csctl`

1. Detect the user's OS (macOS, Linux, or Windows) and check `uv --version` and `python3 --version` (or `python --version` on Windows).
2. If `uv` is missing, guide the user to install it (or install it with their permission):
   - **macOS / Linux:**
     ```bash
     curl -LsSf https://astral.sh/uv/install.sh | sh
     ```
   - **Windows (PowerShell):**
     ```powershell
     powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
     ```
   Restart the shell or update `PATH` so `uv` is available.
3. Ask once (or default to direct install if the user does not plan to edit the code) which install mode they prefer:
   - **Direct global install (recommended for most users):**
     ```bash
     uv tool install git+https://github.com/Jaaayden/csctl.git
     ```
   - **Editable clone (if they plan to customize or contribute):**
     ```bash
     git clone https://github.com/Jaaayden/csctl.git
     uv tool install --editable ./csctl
     ```
   *(Requires Python 3.12+; `uv` can install it automatically with `uv python install 3.12` if needed.)*
4. Verify installation:
   ```bash
   csctl --version
   ```
   If `csctl` is not found on `PATH`, run `uv tool update-shell` and open a new shell (or add `~/.local/bin` / `%USERPROFILE%\.local\bin` to `PATH`).

---

## Step 2: Authenticate with CryoSPARC

1. Ask the user for their **CryoSPARC web/API base URL** (for example, `http://cryosparc.example.local:39000` or `https://cryosparc.example.org`).
2. Check whether an auth session is already cached under `~/.config/cryosparc-tools/` (without printing token contents).
3. If no valid session exists for that URL, ask the user to run this interactively in their own terminal:
   ```bash
   csctl login --url <BASE_URL>
   ```
   Wait for them to confirm login succeeded. Do not ask them to share their password in chat.

---

## Step 3: Auto-Discover Lanes & Gather Config in One Batch

1. Ensure a config file exists (do **not** overwrite an existing one without asking):
   ```bash
   csctl init
   ```
   Config location:
   - macOS / Linux: `~/.config/csctl/config.toml`
   - Windows: `%USERPROFILE%\.config\csctl\config.toml`
   - Override anytime with `CSCTL_CONFIG=/path/to/config.toml`
2. Set `[instance].base_url` to the user's URL (leave `email`, `password`, and `license` empty).
3. Run a quick read-only discovery check:
   ```bash
   csctl --json doctor
   ```
   Use `cryosparc_api.lanes` from the output to see all registered CryoSPARC lanes automatically.
4. Present the discovered lanes to the user and ask **one concise batch** of questions for only what cannot be auto-discovered:
   - **Lanes & mode (`[scheduler]`, `[[lanes]]`):**
     - Which lanes should be enabled? Any lanes to block in `disabled_lanes` (for example, a shared or reserved queue)? Optional `default_lane`?
     - For each enabled lane, do they want **API-only mode** (`ssh_host = ""`, zero SSH setup) or **SSH + API mode** (`ssh_host = "user@host"` or an alias from `~/.ssh/config`)?
       - *Tip:* API-only covers `doctor`, `gpu` (via `find_nodes()` + active jobs), `projects`, `workspaces`, `job`, `submit`, `watch`, `curate`, and `eval nu`. Add SSH only if they also want live `nvidia-smi` telemetry, `watch-copy`, `inspect summary`, or remote `eval abinit` montages.
     - Optional storage affinity (`local_paths`, `shared_paths`, `shared_priority`) and GPU limits (`gpus_idle`, `gpus_busy`, `max_gpus`, `mem_cache_gb`).
   - **Microscope presets (`[microscopes.<name>]`):**
     - One or more preset names (default: `default`), movie extensions (e.g., `.tif`, `.tiff`, `.eer`), gain extensions (e.g., `.mrc`, `.gain`), `exclude_patterns` (e.g., `["*_gain.*", "*gain_ref*"]`), `psize_A`, `accel_kv`, `cs_mm`, and `total_dose_e_per_A2`.
   - **Optional workflow defaults (`[defaults]`, `[class2d_presets.<name>]`, `[gpu_sharing]`):**
     - Clearly tell the user these are **all optional** — omitting them preserves CryoSPARC native defaults. Only collect values they explicitly want (full schema is in `src/csctl/config.py`).
     - Leave `[gpu_sharing].enabled = false` unless the user explicitly wants multi-job packing on clean free GPUs.
   - **Notifications & language (`[notify]`, `[ui]`):**
     - Notification provider: `none` (default), `bark`, or `webhook`. If they choose `bark` or `webhook`, remind them to keep the URL/headers private and offer to either let them paste it locally into `config.toml` or insert it without echoing it back.
     - Language: `[ui].lang = "en"` (default) or `"zh"`.

---

## Step 4: Write `config.toml` & Harden Permissions

1. Write the user's confirmed settings cleanly to `~/.config/csctl/config.toml` using the template structure from `config.example.toml`:
   ```toml
   [instance]
   base_url = "http://cryosparc.example.local:39000"
   email = ""
   password = ""
   license = ""
   timeout = 15

   [scheduler]
   disabled_lanes = []
   default_lane = ""

   [[lanes]]
   name = "default"
   ssh_host = "" # leave empty for API-only mode, or "user@host" for SSH+API
   remote_python = "" # optional; auto-detected via CryoSPARC worker_bin_path / PATH
   local_paths = []
   shared_paths = []
   shared_priority = 0
   gpus_idle = 1
   gpus_busy = 1
   max_gpus = 1
   mem_cache_gb = 64.0

   [microscopes.default]
   extensions = [".tif", ".tiff"]
   gain_extensions = [".mrc", ".gain"]
   exclude_patterns = ["*_gain.*", "*gain_ref*"]
   psize_A = 1.0
   accel_kv = 300.0
   cs_mm = 2.7
   total_dose_e_per_A2 = 50.0

   [defaults]
   output_f16 = false
   compute_use_ssd = true
   box_size_pix = 256

   [gpu_sharing]
   enabled = false
   prefer_free_gpus_first = true
   max_jobs_per_gpu = 2
   max_box_pix = 0
   allowed_job_types = ["homo_abinit", "hetero_refine"]

   [notify]
   provider = "none" # "none" | "bark" | "webhook"
   bark_url = ""
   bark_group = "CryoSPARC"
   webhook_url = ""
   webhook_headers = {}

   [watch]
   poll_interval_sec = 60
   stall_minutes = 60
   copy_stall_minutes = 10
   max_net_errors = 5
   heartbeat_sec = 0
   bark_on_intermediate_complete = true
   bark_on_fail = false
   bark_on_disconnect = false

   [ui]
   lang = "en" # "en" | "zh"
   ```
2. On POSIX (macOS / Linux), tighten permissions:
   ```bash
   chmod 0700 ~/.config/csctl
   chmod 0600 ~/.config/csctl/config.toml
   ```

---

## Step 5: Read-Only Verification & Troubleshooting

Run these read-only checks and confirm all succeed:

```bash
csctl doctor
csctl gpu
csctl projects list
```

If anything fails, use this table to fix it immediately before finishing:

| Symptom | Cause / Fix |
| :--- | :--- |
| `csctl: command not found` | Run `uv tool update-shell`, restart the shell, or add `~/.local/bin` (`%USERPROFILE%\.local\bin` on Windows) to `PATH`. |
| `401` / unauthorized / expired session | Re-run `csctl login --url <BASE_URL>` interactively in the terminal. |
| Connection refused / timeout | Verify VPN/intranet access, URL scheme (`http://` vs `https://`), and CryoSPARC port. |
| `SSH FAIL` / `Permission denied` | `csctl` runs SSH with `BatchMode=yes` (no password prompts). Set up SSH key auth / `~/.ssh/config`, or set `ssh_host = ""` for API-only mode. |
| `remote_python_ok: false` | Set `remote_python` on that lane to a Python environment that can `import numpy, scipy, matplotlib, PIL` (typically the CryoSPARC worker pixi/conda Python). Note: this only affects remote rendering (`inspect summary`, `eval abinit`). |
| `Lane ... is disabled` | Review `[scheduler].disabled_lanes` in `config.toml`. |
| `api-only` lane shows `lane not found` | Ensure `[[lanes]].name` matches the exact lane name returned by `cryosparc_api.lanes` in `csctl --json doctor`. |

---

## Step 6: Optional Agent Skill & Multi-Device Private Backup

After verification succeeds, briefly ask if the user wants either of these:

1. **Install `SKILL.md` for future CryoSPARC tasks** (so the agent knows `csctl` commands automatically):
   - From a local clone, symlink or copy `SKILL.md`; for a direct `uv tool install`, fetch `https://raw.githubusercontent.com/Jaaayden/csctl/main/SKILL.md`.
   - Common destinations:
     - Antigravity: `~/.gemini/config/skills/cryosparc-csctl/SKILL.md`
     - Codex: `~/.codex/skills/cryosparc-csctl/SKILL.md`
     - Claude Code: `~/.claude/skills/cryosparc-csctl/SKILL.md`
2. **Back up & sync `config.toml` across machines:**
   - Store `config.toml` in the user's own **private** dotfiles/config repository (never in the public `csctl` repo) and symlink it to `~/.config/csctl/config.toml` (`chmod 0600`).
   - Keep `~/.config/csctl/state/` local to each machine (do not commit runtime state).

---

## Step 7: Final Summary

Provide a concise summary showing:

- Installed `csctl` version and install mode
- Config path (never print secret values) and language setting
- `csctl doctor` status per lane (`ssh+api` or `api-only`)
- Whether `SKILL.md` was installed
- 3 ready-to-use read-only commands:
  ```bash
  csctl projects list
  csctl gpu
  csctl status <PROJECT_UID>
  ```
