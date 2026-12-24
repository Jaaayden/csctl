# `csctl` Methodology Learning & Paper Methods Playbook for AI Agents

This playbook instructs an AI agent (Antigravity, Codex, Claude Code, Cursor, etc.) on how to use [`csctl`](https://github.com/Jaaayden/csctl) to:

1. **Mode A** — Learn a reusable CryoSPARC processing methodology from an existing project or workspace.
2. **Mode B** — Learn a processing methodology from an external case (paper Methods, CryoSPARC tutorial, notes, or SOP).
3. **Mode C** — Draft publication-grade (*Cell* / *Nature* / *Science* style) Cryo-EM **Methods**, **Table 1 statistics**, and **Extended Data processing flowcharts / validation figures**.

## Agent Rules

- **Respond in the user's language.** Keep CLI flags, CryoSPARC job type keys, TOML keys, parameter names, and paths verbatim.
- **Read-only on CryoSPARC.** Never create, modify, queue, clear, or kill any CryoSPARC job during methodology extraction or manuscript drafting.
- **Never commit private data.** Do not paste lab hosts, credentials, internal paths, raw project directories, or project-specific secrets into public repositories or example files. Pass `--redact-paths` whenever producing shareable exports.
- **Separate reusable habits from dataset-specific numbers.** Never silently promote protein-specific values (box size, particle diameter, symmetry, defocus cutoff for a single grid, final particle count) into global defaults in `~/.config/csctl/config.toml`.
- **Be honest about missing facts.** When drafting Methods or Table 1, clearly mark any item not stored inside CryoSPARC (microscope model, camera, energy filter slit width, calibrated magnification, model building/refinement statistics, EMDB/PDB/EMPIAR IDs) as `[TBD — confirm with user]` instead of guessing.

---

## Mode A: Learn a Methodology from a CryoSPARC Project / Workspace

Use this mode when the user points you to an existing CryoSPARC project (`P#`), workspace (`W#`), or final map job (`J#`).

### Step 1: Export the Project Graph (One Command)

Run a single read-only export instead of calling `csctl job info` in a loop:

```bash
# Full completed/waiting project summary
csctl export <P> --redact-paths --out /tmp/<P>_export.md

# Focused lineage from final map(s) plus 1-hop comparison branches (recommended)
csctl export <P> --final <J_FINAL> --include-siblings --redact-paths --out /tmp/<P>_export.md

# Scope to specific workspace(s) or auto-detected final jobs
csctl export <P> --workspace <W1,W2> --final-only --include-siblings --redact-paths --out /tmp/<P>_export.md
```

Use `--format json` (or `--out *.json`) if you want structured machine-readable data alongside Markdown. Add `--no-logs` only if you want to skip targeted event-log lookups (`local_resolution`, `inspect_picks_v2`, RBMC `h1/h2/h3`) for faster triage.

### Step 2: Analyze Signal vs. Noise

From the export, extract and organize:

1. **Acquisition & microscope profile**: voltage (`kV`), `Cs` (`mm`), total dose (`e⁻/Å²`), raw vs. effective pixel size (`Å`), movie format, frame count, and amplitude contrast.
2. **Preprocessing & curation strategy**: Patch Motion settings, Patch CTF settings, whether `junk_detector_v1` / `denoise_train` were used, `curate_exposures_v2` acceptance ratio and thresholds, and `inspect_picks_v2` thresholds (`NCC`, `local power`).
3. **Picking, classification & cleanup path**: picker sequence (`blob_picker_gpu` / `template_picker_gpu` / `topaz_extract`), extraction box size / downsampling, whether 2D classification was run or skipped, 3D sorting path (`homo_abinit`, `hetero_refine`, `class_3D`), duplicate removal distance, and re-extraction steps.
4. **Refinement & polishing sequence**: symmetry (`C1` or `Cₙ`/`Dₙ`), `do_dynamic_mask`, mask routing (`mask` vs. `mask_fsc_auto`), Global/Local CTF refinement settings, `rebalance_3D`, RBMC (`max_processing_stage` and fitted `h1/h2/h3`), and Local Refinement priors.
5. **A/B comparisons (`[sibling]` branches)**: identify sibling jobs that tested different parameters or optional stages, and compare FSC 0.143 (NoMask / Loose / AutoTight / Corrected), B-factor, and cFAR to record *what helped* vs. *what regressed*.
6. **Human decision gates**: note where manual judgment was required (e.g., `select_2D`, initial model selection, full-box re-extraction, symmetry confirmation, final mask generation).

### Step 3: Confirm Reusable vs. Dataset-Specific Settings (One Batch)

Present your distilled draft in **one concise message** split into three buckets:

- **Reusable CLI defaults (`~/.config/csctl/config.toml`)** — e.g., `[microscopes.<name>]`, `[defaults]` (`output_f16`, `compute_use_ssd`, `use_junk_detector`, `downstream_mask_output`, `nu_do_dynamic_mask`, etc.), and `[class2d_presets.<name>]`.
- **Reusable decision rules (Agent rule / Skill file)** — qualitative heuristics, stopping criteria, curation principles, and comparison rules.
- **Dataset-specific values (keep as notes only, do not set as defaults)** — box size, particle diameter, target symmetry, dataset defocus range, final particle count, sample-specific thresholds.

Ask the user to confirm which items to save and where to write the rule file.

### Step 4: Persist Dual Outputs (Incremental Merge)

After confirmation:

1. **Machine-readable parameters**: inspect existing `~/.config/csctl/config.toml` first (never overwrite unrelated sections, `[instance]`, `[[lanes]]`, or `[notify]`). Merge confirmed keys against the schema in `src/csctl/config.py`, tighten permissions (`chmod 0600` on POSIX), and verify with `csctl doctor`.
2. **Human/Agent decision rules**: write or incrementally merge into the user's chosen rule or skill file (for example, `~/.codex/skills/...`, `~/.claude/skills/...`, or a private config repo rule), preserving any existing valid rules and clearly marking what was learned from which project (without leaking private paths).

---

## Mode B: Learn a Methodology from an External Case

Use this mode when the user provides a paper Methods section, PDF, URL, tutorial, or lab protocol instead of a live CryoSPARC project.

1. **Extract the workflow structure** from the source text: stage order, software versions, key parameters, filtering criteria, polishing strategy, and rationale.
2. **Ground every step against CryoSPARC v5.1 schemas** using read-only discovery commands:
   ```bash
   csctl job types [--category <category>]
   csctl job spec <job_type> [--json]
   ```
   Flag any terminology differences between older software (e.g., RELION, CryoSPARC v3/v4) and CryoSPARC v5.1, and mark parameters with no direct v5.1 equivalent as manual notes rather than inventing keys.
3. **Run the same Step 3 confirmation & Step 4 dual-output merge** as Mode A so the learned protocol lives cleanly in `config.toml` + the user's rule/skill file.

---

## Mode C: Draft CNS-Style Methods, Table 1 & Extended Data Figures

Use this mode when the user wants a *Cell* / *Nature* / *Science* compliant cryo-EM data processing write-up, Table 1 statistics sheet, or processing flowchart.

### Step 1: Export Lineage + Publication Plot Assets

```bash
csctl export <P> \
  --final <J_FINAL_1,J_FINAL_2> \
  --include-siblings \
  --figures-dir ./paper_figs \
  --redact-paths \
  --out ./paper_export.md
```

This pulls all job metrics via CryoSPARC API (no SSH required) and downloads latest vector/raster plot assets into `./paper_figs/<JOB_UID>/` (`selected_2d_classes`, `fsc_autotight`, `viewing_direction`, `cfscs`, `guinier_plot`, `local_res_map`, `local_res_hist`, `3dfsc_slices`, `fourier_sampling`, including `.pdf`, `.png`, `.txt`, and `.bld` where available).

### Step 2: CNS Reporting Checklist (Auto-Extracted vs. User-Provided)

| Category | Auto-extracted by `csctl export` | Ask user to confirm (`[TBD]`) |
| :--- | :--- | :--- |
| **Data collection** | Movie count, format, shape, frames, voltage (kV), Cs (mm), total dose & dose/frame (e⁻/Å²), raw pixel size (Å), defocus range (μm) | Microscope model, detector/camera model, energy filter slit width (eV), nominal magnification, counting/super-res mode, acquisition software (EPU/SerialEM) |
| **Preprocessing & picking** | CryoSPARC version(s), effective pixel size, frame range, amp contrast, curation counts/kept %/thresholds, junk detection stats, picker type, initial picked/extracted counts, box size, downsampling | Rationale for custom thresholds if unusual |
| **Classification & sorting** | Exact DAG node sequence, 2D class counts & kept/excluded particles, 3D class splits (count & % per class), duplicate removal counts, re-extraction box size & pixel size | Visual criteria used to pick good 2D/3D classes, whether ChimeraX inspection was performed |
| **Refinement & polishing** | Symmetry, final particle count, box/pixel size, `do_dynamic_mask`/mask type, Global/Local CTF settings, RBMC stage & fitted `h1/h2/h3`, Local Refinement settings | Custom focus mask generation tool/threshold/padding (if created externally), map sharpening software (e.g., DeepEMhancer / Phenix) if external |
| **Validation** | 6-curve FSC 0.143 (NoMask, Spherical, Loose, Res, AutoTight, Corrected), FSC 0.5, Guinier B-factor (Å²), cFAR, Orientation Diagnostics (tFAR, SCF*, cFSC range), Local Resolution (min/p25/median/p75/max) | Atomic model building/refinement stats (PDB template, RMSD bonds/angles, MolProbity, clashscore, Ramachandran, rotamer outliers), EMDB/PDB/EMPIAR accession codes |

### Step 3: Deliverables

Produce clean, editable outputs matching CNS conventions:

1. **Methods prose** ("Cryo-EM data processing" subsection) written in past tense with exact CryoSPARC version(s), software citations, and verifiable counts/thresholds from `paper_export.md` — keeping `[TBD]` placeholders for non-CryoSPARC items.
2. **Table 1 (Data collection, processing, and map validation statistics)** covering every finalized map side-by-side (`final_maps`).
3. **Extended Data processing flowchart** (Mermaid `flowchart TD` or clean SVG) tracing every tier from raw movies → motion/CTF/curation → picking/extraction → 2D/3D sorting → refinement/polishing → final map(s), displaying **exact particle/micrograph counts, retention %, symmetry, box/pixel size, and GSFSC 0.143 resolution** at each major node, plus indicating which downloaded figure assets from `./paper_figs/` map to each validation panel (representative 2D classes, GSFSC curves, viewing direction distribution, local resolution map & histogram).
