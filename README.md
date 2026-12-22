# csctl — 跨平台 CryoSPARC v5.1 CLI 工具箱

`csctl` 是一个**纯通用、外部配置驱动**的 CryoSPARC v5.1 命令行工具箱，面向人工终端操作和 AI Agent 协作：

- **0 Token 事件驱动守望**：`csctl watch` / `csctl watch-copy` 在本地后台轮询 CryoSPARC API 与远端目录快照，支持基于进度变化的卡死检测（不误伤长耗时运行中的任务）、跨平台防休眠（macOS `caffeinate` / Windows `SetThreadExecutionState` / Linux `systemd-inhibit`）与幂等通知（Bark / Webhook / none）。
- **标准化管道构建器**：通过 `--dry-run` 预览完整连线与参数，覆盖项目初始化、预处理、模板挑点、Ab-Initio 3D 拆批与余数合并、重提取、2D 分类、NU 精修、取向重平衡、Global CTF、曝光分组、RBMC、Local Refinement、交互式 Curate/Inspect 以及 Ab-Initio / FSC 评估。
- **零硬编码、零密钥入库**：不包含任何个人实验室配置、经验参数或默认科学策略；所有实例地址、SSH 主机、存储路由、电镜光学参数、可选默认值与通知凭据均保存在本机 `~/.config/csctl/config.toml`（POSIX 权限 `0600`）。

---

## 安装

依赖 Python 3.12+ 与 [`uv`](https://docs.astral.sh/uv/)：

```bash
# 方式一：克隆后可编辑安装
git clone https://github.com/Jaaayden/csctl.git
uv tool install --editable ./csctl

# 方式二：直接从 GitHub 安装
uv tool install git+https://github.com/Jaaayden/csctl.git

csctl --version
```

## AI 引导初始化（可选）

可将本 `README.md` 交给 AI Agent，按以下步骤协助生成本机配置：

1. 运行 `csctl init` 生成 `~/.config/csctl/config.toml` 模板（POSIX 保持目录 `0700`、文件 `0600`）。
2. 向用户确认并填写以下信息：
   - **CryoSPARC 实例（`[instance]`）**：`base_url`；如已通过 `~/.config/cryosparc-tools/` 缓存登录态，则 `email`/`password`/`license` 留空。
   - **计算节点与路由（`[scheduler]`、`[[lanes]]`）**：lane 名称、SSH 目标（`user@host` 或 SSH alias）、可选 `remote_python`、`local_paths` / `shared_paths` / `shared_priority`、`disabled_lanes`、默认 GPU 数与内存缓存大小。
   - **电镜预设（`[microscopes.<name>]`）**：movie 与 gain 扩展名、排除模式、`psize_A`、`accel_kv`、`cs_mm`、`total_dose_e_per_A2`。
   - **可选默认覆盖（`[defaults]` / `[class2d_presets.<name>]` / `[gpu_sharing]`）**：未填写项保持 CryoSPARC 原生默认行为；所有字段见 [`src/csctl/config.py`](./src/csctl/config.py)。
   - **通知方式（`[notify]`）**：`bark`、`webhook` 或 `none`。切勿将密钥提交到 Git，也不要在未获要求时发送测试推送。
3. 运行只读自检验证：
   ```bash
   csctl doctor
   csctl gpu
   ```
4. 将 [`SKILL.md`](./SKILL.md) 复制或链接到你的 Agent 技能目录（可选）。

---

## 跨平台说明

| 平台 / 环境 | 说明 |
| :--- | :--- |
| **macOS / Linux / Windows 10+** | 仅依赖 Python 3.12+ 与 `cryosparc-tools~=5.1.0`（无外部 `curl` / `mrcfile` 依赖），防休眠按系统自动切换。 |
| **后台监控** | 默认一直运行直至任务完成、进入 `waiting`、失败、卡死或失联（退出码 `0/2/3/4/5/130`）；可传 `--max-wait <秒>` 做有界阻塞等待。 |

---

## 常用命令速查

| 类别 | 命令示例 |
| :--- | :--- |
| 初始化与自检 | `csctl init` / `csctl doctor` / `csctl gpu --data-path /path/to/data` |
| 状态与守望 | `csctl status P1 J1,J2` / `csctl watch P1 J1,J2 --workspace W1` / `csctl watch-copy --dir /path/to/movies --expected 1000 --microscope default` |
| 项目与预处理 | `csctl project-init P1` / `csctl submit preproc P1 W1 --data-dir /path/to/movies --microscope default --until inspect --dry-run` |
| 交互式筛选 | `csctl curate summary P1 J5` / `csctl curate apply P1 J5 --threshold <field>:<min>:<max>` |
| 挑点检查 | `csctl inspect summary P1 J8` / `csctl inspect apply P1 J8 --ncc-min <v> --power-min <lo> --power-max <hi>` |
| 挑颗粒与 3D | `csctl submit template-pick P1 W1 --micrographs J6:exposures --volume J11:volume --diameter <A>` / `csctl submit abinit-round P1 W1 --particles J10:particles --k <K> [--splits <N>]` |
| 评估与对比 | `csctl eval abinit P1 J12,J13 [--ref J11:0]` / `csctl eval nu P1 J20,J21` |
| 重提与精修 | `csctl submit reextract P1 W1 --micrographs J6:exposures --particles J12:particles` / `csctl submit class2d P1 W1 --particles J10:particles [--preset <name>] [--k <K>]` |
| 高阶精修与局精 | `csctl submit nu P1 W1 ...` / `csctl submit rebalance P1 W1 ...` / `csctl submit global-ctf P1 W1 ...` / `csctl submit exp-split P1 W1 ...` / `csctl submit rbmc P1 W1 ...` / `csctl submit local P1 W1 ...` |

所有 `submit` 命令均支持 `--dry-run`，可在正式提交前预览完整连线与参数。完整参数通过 `csctl <cmd> --help` 查看。

## 安全与多设备配置管理

- `config.toml`、`state/`、`*.jpg`、`*.png` 已被 `.gitignore` 忽略。
- `csctl doctor` 与通知错误日志会自动对 Bark key、token、password、license 脱敏。
- 本地运行状态与看板默认保存在 `~/.config/csctl/state/`（可用 `CSCTL_STATE_DIR` 覆盖）。
- 如需跨设备备份和同步你的私有 `config.toml`，可将其保存在个人**私有**配置仓库并软链接至 `~/.config/csctl/config.toml`（不要放进本公开仓库）。
