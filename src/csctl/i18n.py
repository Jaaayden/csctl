"""Lightweight i18n helpers for csctl (English default, Simplified Chinese optional)."""

from __future__ import annotations

import os
from typing import Any

SUPPORTED_LANGS = ("en", "zh")

MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "watch_unreachable_title": "{prefix} watch unreachable",
        "watch_unreachable_body": "Failed to reach CryoSPARC {errors} times in a row: {err}",
        "watch_failed_title": "{prefix} {job} {status}",
        "watch_failed_body": "{job_type} ended with status ({status}): {msg}",
        "watch_done_title": "{prefix} {job} completed",
        "watch_done_body": "{job_type} completed (duration {duration})",
        "watch_done_outputs": " | outputs: {outputs}",
        "watch_done_next": " | next: {next_job}",
        "watch_manual_title": "{prefix} {job} waiting for action",
        "watch_manual_body": "{job_type} is waiting. Please review and continue in the CryoSPARC UI.",
        "watch_all_done_title": "{prefix} all jobs completed ({count} jobs)",
        "watch_all_done_body": "Completed: {names}",
        "watch_hb_title": "{prefix} progress heartbeat",
        "watch_hb_body": "Progress {done}/{total} | active {job} {job_type} ({status}){prog}{eta}",
        "copy_unreachable_title": "Copy watch unreachable: {name}",
        "copy_unreachable_body": "Failed to reach {host} {errors} times in a row: {err}",
        "copy_done_title": "Copy completed: {name}",
        "copy_done_body": "Detected {count}/{expected} movie files ({gb:.1f} GiB), stable for {stable}s.",
        "copy_stalled_title": "Copy stalled: {name}",
        "copy_stalled_body": "Stuck at {count}/{expected} ({gb:.1f} GiB) for {minutes} min with no changes.",
    },
    "zh": {
        "watch_unreachable_title": "{prefix} 监控失联告警",
        "watch_unreachable_body": "连续 {errors} 次无法连接 CryoSPARC: {err}",
        "watch_failed_title": "{prefix} {job} {status}",
        "watch_failed_body": "{job_type} 状态异常 ({status}): {msg}",
        "watch_done_title": "{prefix} {job} 完成",
        "watch_done_body": "{job_type} 已完成（耗时 {duration}）",
        "watch_done_outputs": " | 输出: {outputs}",
        "watch_done_next": " | 下步: {next_job}",
        "watch_manual_title": "{prefix} {job} 待人工操作",
        "watch_manual_body": "{job_type} 已进入 waiting 状态，请在 CryoSPARC 界面确认/操作。",
        "watch_all_done_title": "{prefix} 阶段全部完成 ({count} jobs)",
        "watch_all_done_body": "已完成: {names}",
        "watch_hb_title": "{prefix} 进度心跳",
        "watch_hb_body": "进度 {done}/{total} | 当前 {job} {job_type} ({status}){prog}{eta}",
        "copy_unreachable_title": "拷数据监控失联: {name}",
        "copy_unreachable_body": "连续 {errors} 次无法访问 {host}: {err}",
        "copy_done_title": "数据拷贝完成: {name}",
        "copy_done_body": "已检测到 {count}/{expected} 个 movie 文件（{gb:.1f} GiB），稳定 {stable}s。",
        "copy_stalled_title": "数据拷贝疑似断传: {name}",
        "copy_stalled_body": "停留在 {count}/{expected}（{gb:.1f} GiB），已连续 {minutes} 分钟无变化，未启动后续任务。",
    },
}


def normalize_lang(lang: str | None) -> str:
    """Normalize a language tag to a supported code ('en' default, 'zh' optional)."""
    if not lang:
        return "en"
    norm = lang.strip().lower()
    if norm.startswith("zh"):
        return "zh"
    return "en"


def resolve_lang(cli_lang: str | None = None, config_lang: str | None = None) -> str:
    """Resolve effective language with precedence: CLI > CSCTL_LANG > config [ui].lang > 'en'."""
    for candidate in (cli_lang, os.environ.get("CSCTL_LANG"), config_lang):
        if candidate and str(candidate).strip():
            return normalize_lang(str(candidate))
    return "en"


def t(lang: str | None, key: str, **kwargs: Any) -> str:
    """Format a localized message string, falling back to English if missing."""
    code = normalize_lang(lang)
    template = MESSAGES.get(code, {}).get(key) or MESSAGES["en"][key]
    return template.format(**kwargs) if kwargs else template
