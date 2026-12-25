<div align="center">

# csctl

**面向终端用户与 AI Agent 的跨平台、外部配置驱动 CryoSPARC v5.1 CLI 工具箱。**

[![Python 3.12+][badge-python]][link-pyproject]
[![CryoSPARC v5.1][badge-cryosparc]][link-cryosparc-tools]
[![Platform: macOS | Linux | Windows][badge-platform]](#手动安装与快速上手)
[![License: MITNC-1.1][badge-license]](./LICENSE)

[English](./README.md) | **简体中文**

[核心特性](#核心特性) · [架构与示例](#架构与输出示例) · [AI Agent 安装](#使用-ai-agent-快速安装推荐) · [手动安装](#手动安装与快速上手) · [命令速查](#命令速查) · [隐私与安全](#隐私安全与数据透明度) · [常见问题](#常见问题与排错) · [许可证](#许可证)

</div>

---

## 核心特性

`csctl` 基于 `cryosparc-tools~=5.1.0` 构建，是一个**纯通用、外部配置驱动**的 CryoSPARC v5.1 命令行工具箱（支持 macOS / Linux / Windows 10+，Python 3.12+），让人工终端与 AI Agent 无需拼接临时 Python 脚本或硬编码实验室凭据即可稳定操作集群。

- **0 Token 事件驱动守望**：`csctl watch` / `csctl watch-copy` 在本地后台轮询 CryoSPARC API 与远端目录快照，支持基于进度变化的卡死检测（不误伤持续推进的长任务）、可选无限退避重连（`--max-net-errors 0`）、跨平台防休眠（`caffeinate` / `SetThreadExecutionState` / `systemd-inhibit`）与幂等通知（`bark` / `webhook` / `none`）。
- **完整的 CryoSPARC v5.1 CLI 能力**：包含标准化管道构建器、任意任务提交（`csctl submit job`）、项目/工作区管理、任务详情/日志/参数 schema/生命周期管理，以及 v5 工作流与蓝图查询；所有写操作均支持 `--dry-run`。
- **只读项目导出与方法论学习工作流**：`csctl export` 一键导出高信噪比 DAG、非默认参数 diff、FSC/B-factor/cFAR/局部分辨率统计、CNS Table 1 事实表与可选论文图件（PDF/PNG/TXT），方便 AI Agent 提炼可复用方法论或起草 *Cell*/*Nature*/*Science* 风格 Methods 与流程图。
- **纯 API 与 SSH+API 双模式**：不配置 `ssh_host` 仍可通过原生 `find_nodes()` 和 `browse_files()` API 完成大部分日常工作；配置 SSH 后解锁实时 `nvidia-smi` 状态、拷数据守望与服务端评估拼图。
- **零硬编码、自动脱敏**：仓库不包含任何实验室地址、凭据或个人经验参数；全部配置读取自 `~/.config/csctl/config.toml`（POSIX 权限 `0600`），敏感令牌与 URL 自动脱敏。
- **多语言支持（i18n）**：默认输出英文（`en`），可通过 `--lang`、`CSCTL_LANG` 或 `[ui].lang` 切换简体中文（`zh`）。

### 纯 API 与 SSH+API 模式能力对比

| 能力 | 纯 API 模式（`ssh_host = ""`） | SSH+API 模式（`ssh_host = "user@host"`） |
| :--- | :---: | :---: |
| `doctor`、`projects`、`workspaces`、`job`、`submit`、`status` | 支持 | 支持 |
| `gpu` 可见性 | 支持（`find_nodes()` + 活跃任务） | 支持（实时 `nvidia-smi` 遥测） |
| `watch`（0 Token 任务守望 + 防休眠） | 支持 | 支持 |
| `curate`、`eval nu`、`export`（含 `--figures-dir`） | 支持 | 支持 |
| `watch-copy`（远端目录拷贝快照守望） | — | 支持 |
| `inspect summary`、远端 `eval abinit` 拼图 | — | 支持（需 `remote_python`） |

## 架构与输出示例

### 0 Token 事件驱动守望工作流

```mermaid
flowchart LR
    U["用户或 AI Agent"]
    subgraph Local["本地运行时 (0 LLM Token)"]
        W["本地守望进程"]
        A["防休眠 (caffeinate / Win32 / systemd-inhibit)"]
        S["原子状态存储 (~/.config/csctl/state/)"]
        P["进度与卡死检测 (退避重试)"]
        W --> A
        W --> S
        W --> P
    end
    U -->|"csctl watch / watch-copy"| W
    P -->|"CryoSPARC v5.1 API"| CS["CryoSPARC 服务"]
    P -.->|"可选 SSH (BatchMode=yes)"| GPU["计算节点"]
    P -->|"幂等且脱敏"| N["通知 (bark / webhook / none)"]
    W -->|"退出码 (0 / 2 / 3 / 4 / 5 / 130)"| U
```

### 输出示例：`--dry-run` 提交计划

以下为使用仓库公开示例配置 [`config.example.toml`](./config.example.toml) 实测生成的输出（无需连接真实集群）：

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

### 输出示例：`csctl doctor`（合成脱敏示例）

以下为按 [`src/csctl/cli.py`](./src/csctl/cli.py) 真实输出格式编写的**合成示例**（占位节点与数值，非真实集群抓取）：

```console
$ csctl doctor
csctl 0.1.0 doctor | ok=True
- config: ~/.config/csctl/config.toml (lang=zh)
- api: OK (['gpu-node-1', 'api-node'])
- auth: token expires in 364.9d (2027-12-24)
- notify: bark group=CryoSPARC (https://api.day.app/***MASKED***)
- microscopes: default
- lane gpu-node-1: 2/4 free | py=OK
- lane api-node: 1/2 free | mode=api-only
```

## 使用 AI Agent 快速安装（推荐）

将下面一句话复制给你的 AI Agent（Antigravity、Codex、Cursor 等）：

```text
请阅读 https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-setup.md，帮我安装并配置 csctl。
```

如果已经克隆了本仓库，也可以直接让 Agent 读取本地的 [`docs/agent-setup.md`](./docs/agent-setup.md)。所有只读命令均支持 `--json` 机器可读输出，也可按需将 [`SKILL.md`](./SKILL.md) 复制或软链接到 Agent 的技能目录。

## 使用 AI Agent 学习方法论与起草论文 Methods

让 AI Agent 从已有 CryoSPARC 项目或外部案例/论文中沉淀可复用方法论，或直接基于最终任务链起草 CNS 风格 Methods、Table 1 与处理流程图：

```text
请阅读 https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-methodology.md，从项目 <P1>（或我提供的这篇论文/案例）中提炼可复用的 CryoSPARC 处理方法论。
```

```text
请阅读 https://raw.githubusercontent.com/Jaaayden/csctl/main/docs/agent-methodology.md，对 <P1> 执行 csctl export（--final <J_FINAL> --include-siblings --figures-dir ./paper_figs --redact-paths），帮我整理 Methods、Table 1 和处理流程图。
```

完整流程与检查清单见 [`docs/agent-methodology.md`](./docs/agent-methodology.md)。

## 手动安装与快速上手

### 平台兼容性

| 操作系统 | 环境要求 | 防休眠机制 | 默认配置路径 |
| :--- | :--- | :--- | :--- |
| macOS | Python 3.12+、[`uv`][link-uv] | `caffeinate -is` | `~/.config/csctl/config.toml` |
| Linux | Python 3.12+、[`uv`][link-uv] | `systemd-inhibit`（若已安装） | `~/.config/csctl/config.toml` |
| Windows 10+ | Python 3.12+、[`uv`][link-uv] | `SetThreadExecutionState` | `%USERPROFILE%\.config\csctl\config.toml` |

### 1. 安装

```bash
# 方式一：直接从 GitHub 安装
uv tool install git+https://github.com/Jaaayden/csctl.git

# 方式二：克隆后可编辑安装
git clone https://github.com/Jaaayden/csctl.git
uv tool install --editable ./csctl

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
2. 编辑 `~/.config/csctl/config.toml`（字段说明见下方折叠区或 [`config.example.toml`](./config.example.toml)）。
3. 运行只读自检验证：
   ```bash
   csctl doctor
   csctl gpu
   ```
4. 可按需将 [`SKILL.md`](./SKILL.md) 复制或软链接到你的 AI Agent 技能目录。

<details>
<summary><strong>配置段落与环境变量说明</strong></summary>

| 配置段 | 说明 |
| :--- | :--- |
| `[instance]` | 填写 `base_url` 与 API `timeout`（已执行 `csctl login` 时 `email`/`password`/`license` 留空）。 |
| `[scheduler]` 与 `[[lanes]]` | lane 名称、可选 `ssh_host`（留空启用纯 API 模式）、可选 `remote_python`、`local_paths`/`shared_paths`/`shared_priority`、`disabled_lanes`、默认 GPU 数与 `mem_cache_gb`。 |
| `[microscopes.<name>]` | movie/gain 扩展名、`exclude_patterns`、`psize_A`、`accel_kv`、`cs_mm` 与 `total_dose_e_per_A2`。 |
| `[defaults]` / `[class2d_presets.<name>]` / `[gpu_sharing]` | 可选覆盖项；未填写项保持 CryoSPARC 原生默认（完整字段定义见 [`src/csctl/config.py`](./src/csctl/config.py)）。 |
| `[notify]` | `provider = "none" \| "bark" \| "webhook"`、`bark_url`、`bark_group`、`webhook_url`、`webhook_headers`。 |
| `[watch]` | `poll_interval_sec`、`stall_minutes`、`copy_stall_minutes`、`max_net_errors`（`0` = 退避无限重试）、`heartbeat_sec` 与告警开关。 |
| `[ui]` | 输出与通知语言：`lang = "en"`（默认）或 `"zh"`。 |

**环境变量：**

- `CSCTL_CONFIG`：覆盖配置文件路径（等价于 `--config`）。
- `CSCTL_STATE_DIR`：覆盖运行状态目录（默认 `~/.config/csctl/state`）。
- `CSCTL_LANG`：覆盖输出语言（`en` / `zh`）；优先级为 `--lang` > `CSCTL_LANG` > `[ui].lang` > `en`。

</details>

## 命令速查

全局参数：`--version`、`--config PATH`、`--lang {en,zh}`、`--json`。完整参数可通过 `csctl <cmd> --help` 查看。

<details>
<summary><strong>完整命令参考表</strong></summary>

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
| 通知发送 | `csctl notify --title "Demo" --body "Message"` |

所有写操作（`submit`、`projects create`、`workspaces create`、`job`）均支持 `--dry-run`。

</details>

<details>
<summary><strong>守望退出码（<code>csctl watch</code> 与 <code>csctl watch-copy</code>）</strong></summary>

| 退出码 | 含义 |
| :---: | :--- |
| `0` | 监控任务全部完成、交互任务进入 `waiting`（配合 `--manual-jobs`），或 `watch-copy` 已稳定完成。 |
| `2` | `job_failed` — 可执行 `csctl job logs <P> <J> --raw` 排查原因。 |
| `3` | `stalled` / `copy_stalled` — 需检查 GPU、SSH 或 I/O 状态。 |
| `4` | `unreachable` — API 或 SSH 连续重试仍不可达。 |
| `5` | `max_wait_reached` — 已到达 `--max-wait` 上限但任务/拷贝仍在进行。 |
| `130` | 被信号中断退出。 |

</details>

## 隐私、安全与数据透明度

| 维度 | 说明 |
| :--- | :--- |
| **本地数据落盘** | 配置文件：`~/.config/csctl/config.toml`（可用 `CSCTL_CONFIG` 覆盖）。守望状态与看板：`~/.config/csctl/state/`（`<PROJECT>_state.json`、`<PROJECT>_status.md`，可用 `CSCTL_STATE_DIR` 覆盖）。CryoSPARC 登录会话：`~/.config/cryosparc-tools/`（由 `cryosparc-tools` 管理）。 |
| **敏感凭据保护** | `csctl init` 与原子状态写入在 POSIX 上强制保持目录 `0700`、文件 `0600`；`csctl login` 无需在 `config.toml` 写明文密码，`csctl doctor` 仅检查 token 过期时间而不读取令牌或邮箱；`mask_secret()` 与 `mask_url()` 会在 `doctor` 与通知报错中自动脱敏 Bark 密钥、Bearer Token、密码、license 与 URL 路径；`csctl export --redact-paths` 可隐去绝对目录路径；SSH 强制 `BatchMode=yes` 与超时保护。 |
| **联网范围与遥测** | **零遥测**，仓库不含任何硬编码实验室地址、凭据或预设。对外请求仅发往你配置的 `[instance].base_url`、可选 `[[lanes]].ssh_host` 以及可选 `[notify]` 端点（默认 `provider = "none"`）。 |

> [!WARNING]
> 切勿将 `~/.config/csctl/config.toml` 或 `~/.config/csctl/state/` 提交到公开仓库。如需多设备同步，请将 `config.toml` 存放在个人**私有**配置仓并软链接至本机（`chmod 0600`），`state/` 仅保留在本机。

## 文档导航

- [`docs/agent-setup.md`](./docs/agent-setup.md) — 面向 AI Agent 的一步到位安装配置剧本。
- [`docs/agent-methodology.md`](./docs/agent-methodology.md) — 方法论沉淀与 CNS 风格 Methods / Table 1 / 流程图起草指南。
- [`SKILL.md`](./SKILL.md) — 可直接挂载到 AI Agent 的 `csctl` 技能说明。
- [`config.example.toml`](./config.example.toml) — 中立的起始配置模板。

## 常见问题与排错

<details>
<summary><strong>常见排错对照表</strong></summary>

| 现象 | 原因与处理方式 |
| :--- | :--- |
| `csctl: command not found` | 执行 `uv tool update-shell` 并重启终端，或将 `~/.local/bin`（Windows 为 `%USERPROFILE%\.local\bin`）加入 `PATH`。 |
| `401` / 未授权 / 会话过期 | 在本地终端重新运行 `csctl login --url <BASE_URL>`（默认有效期 365 天）。 |
| 连接拒绝 / 超时 | 检查 VPN/内网连通性、URL 协议（`http://` vs `https://`）与 CryoSPARC 端口。 |
| `SSH FAIL` / `Permission denied` | `csctl` 使用 `BatchMode=yes` 调用 SSH（不接受交互密码）；请配置密钥登录或 `~/.ssh/config`，或将 `ssh_host` 留空切换至纯 API 模式。 |
| `remote_python_ok: false` | 将该 lane 的 `remote_python` 指向包含 `numpy`、`scipy`、`matplotlib`、`PIL` 的 Python 环境（仅影响 `inspect summary` 与 `eval abinit` 远端出图）。 |
| `Lane ... is disabled` | 检查 `config.toml` 中的 `[scheduler].disabled_lanes`。 |
| `api-only` lane 显示 `lane not found` | 确认 `[[lanes]].name` 与 `csctl --json doctor` 中 `cryosparc_api.lanes` 返回的名称完全一致。 |

</details>

<details>
<summary><strong>常见问题（FAQ）</strong></summary>

**必须配合 AI Agent 才能使用 `csctl` 吗？**
不需要。`csctl` 本身就是标准的独立命令行工具，同时适合人工终端、Shell 脚本与 AI Agent。

**必须配置 SSH 才能使用吗？**
不需要。留空 `ssh_host = ""` 即可使用纯 API 模式，覆盖健康检查、基于 API 的 GPU 可见性、任务提交、守望、`curate`、`eval nu` 与 `export`。

**`csctl watch` 会不会误杀或中断运行很久的精修任务？**
不会。卡死检测依据任务实际进度是否推进，而非仅看总耗时；只要任务持续有进展就不会触发卡死告警。

</details>

## 参与贡献

欢迎通过 GitHub Issues 提交 Bug 反馈或功能建议，也欢迎提交 PR；较大改动建议先开 Issue 讨论范围与设计。

提交 PR 前请运行单元测试（[`pyproject.toml`](./pyproject.toml) 已通过 `[tool.pytest.ini_options]` 配置测试路径）：

```bash
uv run --with pytest pytest
```

**安全漏洞披露：** 切勿在公开 Issue 或 PR 中贴出私有 CryoSPARC 地址、`config.toml`、令牌、Bark 密钥或实验室内部路径；安全问题请通过 GitHub Security Advisories（若已启用）或私下联系维护者反馈。

## 致谢

- [`cryosparc-tools`](https://github.com/cryoem-uoft/cryosparc-tools)（BSD-3-Clause，Structura Biotechnology Inc.）— 核心 CryoSPARC v5.1 Python API 客户端与登录会话缓存。
- [`uv`](https://docs.astral.sh/uv/) — 推荐的 Python 工具链与全局 CLI 安装器（`uv tool install`）。
- [`hatchling`](https://hatch.pypa.io/latest/) — `pyproject.toml` 中配置的构建后端。
- [`pytest`](https://docs.pytest.org/) — `pyproject.toml` 中配置的单元测试框架。
- 系统防休眠原语：macOS `caffeinate`、Windows `SetThreadExecutionState`（通过 `ctypes` 调用 Win32 API）、Linux `systemd-inhibit`。

## 许可证

本项目采用 [**MIT + No Capture License（`MITNC-1.1`）**](./LICENSE)（`SPDX-License-Identifier: LicenseRef-MITNC-1.1`，源码可见协议，非 OSI 认证开源协议）。除被排除方外，个人与商业用户均可自由使用、复制、修改、分发和商用，只需保留版权声明、完整许可条款与第 2 条；在公开作品上训练通用模型同时实施不对称科研限制或 VIP 门控的 AI 实验室及其抓取/训练用途不在授权范围内。软件按“原样”提供，不附带任何担保。

[badge-python]: https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white
[badge-cryosparc]: https://img.shields.io/badge/CryoSPARC-v5.1-0B7285
[badge-platform]: https://img.shields.io/badge/Platform-macOS%20%7C%20Linux%20%7C%20Windows-555555
[badge-license]: https://img.shields.io/badge/License-MITNC--1.1-red.svg
[link-pyproject]: ./pyproject.toml
[link-cryosparc-tools]: https://github.com/cryoem-uoft/cryosparc-tools
[link-uv]: https://docs.astral.sh/uv/
