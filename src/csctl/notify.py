"""Notification dispatcher supporting Bark, generic JSON webhooks, or none."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from csctl.config import NotifyConfig, mask_secret, mask_url


def send_notification(
    cfg: NotifyConfig,
    title: str,
    body: str,
    *,
    group: str | None = None,
    timeout: int = 15,
) -> tuple[bool, str]:
    """Send a notification using stdlib HTTP. Never raises on network failure."""
    provider = (cfg.provider or "none").lower().strip()
    if provider == "none":
        return True, "disabled"

    grp = group if group is not None else (cfg.bark_group or "CryoSPARC")

    if provider == "bark":
        url = (cfg.bark_url or "").strip()
        if not url:
            return False, "bark_url is empty"
        if not url.endswith("/"):
            url = url + "/"
        payload = urllib.parse.urlencode(
            {"group": grp, "title": title, "body": body}
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if 200 <= status < 300:
                    return True, f"bark http={status} ({mask_url(url)})"
                return False, f"bark http={status} ({mask_url(url)})"
        except Exception as exc:
            return False, f"bark error ({mask_url(url)}): {mask_secret(str(exc))}"

    if provider == "webhook":
        url = (cfg.webhook_url or "").strip()
        if not url:
            return False, "webhook_url is empty"
        body_bytes = json.dumps(
            {"title": title, "body": body, "group": grp},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        for k, v in (cfg.webhook_headers or {}).items():
            headers[str(k)] = str(v)
        req = urllib.request.Request(url, data=body_bytes, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if 200 <= status < 300:
                    return True, f"webhook http={status} ({mask_url(url)})"
                return False, f"webhook http={status} ({mask_url(url)})"
        except Exception as exc:
            return False, f"webhook error ({mask_url(url)}): {mask_secret(str(exc))}"

    return False, f"unsupported notify provider: {provider!r}"
