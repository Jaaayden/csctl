[English](./README.md) | **简体中文**

# csctl — 跨平台 CryoSPARC v5.1 CLI 工具箱

`csctl` 是一个基于 `cryosparc-tools~=5.1.0` 的**纯通用、外部配置驱动** CryoSPARC v5.1 命令行工具箱（支持 macOS / Linux / Windows 10+，Python 3.12+），面向人工终端操作和 AI Agent 协作：

- **0 Token 事件驱动守望**：`csctl watch` / `csctl watch-copy` 在本地后台轮询 CryoSPARC API 与远端目录快照，支持基于进度变化的卡死检测（不误伤长耗时运行中的任务）、跨平台防休眠（`caffeinate` / `SetThreadExecutionState` / `systemd-inhibit`）与幂等通知（`bark` / `webhook` / `none`）。
- **完整的 CryoSPARC v5.1 CLI 能力**：包含带 `--dry-run` 的标准化管道构建器、任意任务提交（`csctl submit job`）、项目/工作区管理、任务详情/日志/参数 schema/生命周期管理，以及 v5 工作流与蓝图查询。
- **只读项目导出与方法论学习工作流**：`csctl export` 一键导出高信噪比 DAG、非默认参数 diff、FSC/B-factor/cFAR/局部分辨率统计、CNS Table 1 事实表与可选论文图件（PDF/PNG/TXT），方便 AI Agent 提炼可复用方法论或起草 *Cell*/*Nature*/*Science* 风格 Methods 与流程图。
- **支持纯 API 或 SSH+API 双模式**：未配置 `ssh_host` 时，仍可通过 CryoSPARC 原生 `find_nodes()` 和 `browse_files()` API 完成 `doctor`、`gpu` 和预处理 movie 路径探测；配置 SSH 后可获得实时 `nvidia-smi` 状态与服务端评估拼图。
- **零硬编码、零密钥入库**：不包含任何个人实验室地址、凭据或经验参数；全部配置保存在本机 `~/.config/csctl/config.toml`（POSIX 权限 `0600`），日志自动脱敏。
- **多语言支持（i18n）**：默认语言为英文（`en`），可通过 `--lang`、`CSCTL_LANG` 或 `[ui].lang` 切换简体中文（`zh`）。

---

## 使用 AI Agent 快速安装（推荐）

将下面一句话复制给你的 AI Agent（Antigravity、Codex、Claude Code、Cursor 等）：

```text
请阅读 https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-setup.md，帮我安装并配置 csctl。
```

如果已经克隆了本仓库，也可以直接让 Agent 读取本地的 [`docs/agent-setup.md`](./docs/agent-setup.md)。

## 使用 AI Agent 学习方法论与起草论文 Methods

让 AI Agent 从已有 CryoSPARC 项目或外部案例/论文中沉淀可复用方法论，或直接基于最终任务链起草 CNS 风格 Methods、Table 1 与处理流程图：

```text
请阅读 https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-methodology.md，从项目 <P1>（或我提供的这篇论文/案例）中提炼可复用的 CryoSPARC 处理方法论。
```

```text
请阅读 https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-methodology.md，对 <P1> 执行 csctl export（--final <J_FINAL> --include-siblings --figures-dir ./paper_figs --redact-paths），帮我整理 Methods、Table 1 和处理流程图。
```

完整流程与检查清单见 [`docs/agent-methodology.md`](./docs/agent-methodology.md)。

## 手动安装与配置

### 1. 安装

依赖 Python 3.12+ 与 [`uv`](https://docs.astral.sh/uv/)：

```bash
# 方式一：克隆后可编辑安装
git clone https://github.com/Jaaayden/csctl.git
uv tool install --editable ./csctl

# 方式二：直接从 GitHub 安装
uv tool install git+https://github.com/Jaaayden/csctl.git

csctl --version
```

### 2. 登录认证

使用 `cryosparc-tools` 原生登录缓存会话（默认有效期 365 天，可用 `--days` 调整，无需在 `config.toml` 保存明文密码）：

```bash
csctl login --url http://cryosparc.example.local:39000
```

### 3. 配置与自检

1. 生成配置模板（POSIX 保持目录 `0700`、文件 `0600`）：
   ```bash
   csctl init
   ```
2. 编辑 `~/.config/csctl/config.toml`：
   - **`[instance]`**：填写 `base_url`（已执行 `csctl login` 时 `email`/`password`/`license` 留空）。
   - **`[scheduler]` 与 `[[lanes]]`**：lane 名称、可选 `ssh_host`（留空即启用纯 API 模式）、可选 `remote_python`、`local_paths`/`shared_paths`/`shared_priority`、`disabled_lanes`、默认 GPU 数与内存缓存大小。
   - **`[microscopes.<name>]`**：movie/gain 扩展名、排除模式、`psize_A`、`accel_kv`、`cs_mm`、`total_dose_e_per_A2`。
   - **`[defaults]` / `[class2d_presets.<name>]` / `[gpu_sharing]`**：可选覆盖项；未填写项保持 CryoSPARC 原生默认（字段定义见 [`src/csctl/config.py`](./src/csctl/config.py)）。
   - **`[notify]`**：`bark`、`webhook` 或 `none`。切勿将密钥提交到 Git，也不要在未获要求时发送测试推送。
   - **`[ui]`**：`lang = "en"`（默认）或 `"zh"`。
3. 运行只读自检验证：
   ```bash
   csctl doctor
   csctl gpu
   ```
4. 可按需将 [`SKILL.md`](./SKILL.md) 复制或软链接到你的 AI Agent 技能目录。

> 切勿将 `~/.config/csctl/config.toml` 提交到公开仓库（`csctl doctor` 与通知错误会自动脱敏）；如需多设备同步，请保存在个人**私有**配置仓并软链接至 `~/.config/csctl/config.toml`。

## 常用命令速查

| 类别 | 示例 |
| :--- | :--- |
| 初始化与自检 | `csctl init` / `csctl login [--days 365]` / `csctl doctor`（显示 token 剩余天数） / `csctl gpu [--data-path /path]` |
| 项目与工作区 | `csctl projects list` / `csctl projects create --parent-path /data --title Demo` / `csctl workspaces list P1` / `csctl workspaces create P1 --title Work` |
| 任务详情与生命周期 | `csctl job info P1 J5` / `csctl job logs P1 J5 [--raw] [--tail 50]` / `csctl job types [--category reconstruction]` / `csctl job spec homo_abinit` / `csctl job {kill,clear,restart,clone,clone-chain,queue,set-final,clear-intermediate,apply-blueprint} ... --dry-run` |
| 工作流与蓝图 | `csctl workflows list` / `csctl blueprints list [--job-type class_2D_new]` |
| 状态与守望 | `csctl status P1 [J1,J2]` / `csctl watch P1 J1,J2 --workspace W1 [--max-wait <秒>]` / `csctl watch-copy --dir /path/to/movies --expected 1000 --microscope default` |
| 任意任务提交 | `csctl submit job P1 W1 --type hetero_refine --in particles=J1:particles --in volume=J2:volume,J3:volume --param refine_num_classes=3 --dry-run` |
| 管道构建器 | `csctl project-init P1` / `csctl submit {preproc,template-pick,abinit-round,reextract,class2d,nu,rebalance,global-ctf,exp-split,rbmc,local} P1 W1 ... --dry-run` |
| 交互辅助 | `csctl curate {summary,apply} P1 J5 ...` / `csctl inspect {summary,apply} P1 J8 ...` |
| 评估与对比 | `csctl eval abinit P1 J12,J13 [--ref J11:0]` / `csctl eval nu P1 J20,J21` |
| 导出与报告 | `csctl export P1 [--workspace W1] [--final J50 --include-siblings] [--figures-dir ./figs] [--redact-paths] [--out report.md]` |

所有写操作（`submit`、`projects create`、`workspaces create`、`job`）均支持 `--dry-run`。完整参数通过 `csctl <cmd> --help` 查看。
