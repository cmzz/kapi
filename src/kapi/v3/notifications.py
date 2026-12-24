"""Zero-dependency outbound notifications & Dead Man's Switch heartbeat for Kapi v1.3.0.

Drains the SQLite Transactional Outbox (`notification_outbox`) using pure Python stdlib
(`urllib.request`, `hmac`, `hashlib`, `base64`, `tomllib`) to:
- ntfy (https://ntfy.sh/<topic> or self-hosted, optional Bearer auth, Click link to Mission Control)
- Lark / Feishu custom bot webhook (interactive card + optional HMAC-SHA256 `timestamp\\nsecret` signature)
- Generic JSON webhook (`X-Kapi-Event-Id` + optional `X-Kapi-Signature-256: sha256=<hex>`)
- External Dead Man's Switch heartbeat (`KAPI_HEARTBEAT_URL`, periodic lightweight ping)

Zero-Trust invariants:
- Strictly validates outbound URLs (`http`/`https` only, non-empty host).
- Redacts all outbound text via `oracle._redact` and NEVER puts Bearer tokens in URLs, DB, or errors.
- Network outages NEVER crash `kapi daemon`; rows back off exponentially and deliver on recovery.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from . import oracle as _oracle
from .store import KapiStore, NotFoundError


DEFAULT_NOTIFY_CONFIG_PATH = Path.home() / ".kapi" / "notify.toml"


def _validate_http_url(url: str, *, field_name: str) -> str:
    clean = (url or "").strip()
    if not clean:
        return ""
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"invalid_{field_name}_url: must be http:// or https:// with hostname")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid_{field_name}_url: bad port") from exc
    return clean


def _sanitize_header_value(value: str, *, max_len: int = 200) -> str:
    cleaned = _oracle._redact(str(value or "")).replace("\r", " ").replace("\n", " ").strip()
    return cleaned[:max_len]


def _redact_text(value: str, *, max_len: int = 600) -> str:
    cleaned = _oracle._redact(str(value or "")).strip()
    return cleaned[:max_len]


@dataclass(frozen=True)
class NotifyConfig:
    ntfy_url: str = ""
    ntfy_token: str = ""
    lark_webhook_url: str = ""
    lark_webhook_secret: str = ""
    webhook_url: str = ""
    webhook_secret: str = ""
    control_plane_url: str = ""
    heartbeat_url: str = ""
    heartbeat_interval_sec: float = 60.0
    timeout_sec: float = 10.0

    def has_channels(self) -> bool:
        return bool(self.ntfy_url or self.lark_webhook_url or self.webhook_url)

    def configured_channels(self) -> list[str]:
        out: list[str] = []
        if self.ntfy_url:
            out.append("ntfy")
        if self.lark_webhook_url:
            out.append("lark")
        if self.webhook_url:
            out.append("webhook")
        return out

    def redacted_summary(self) -> dict[str, Any]:
        return {
            "channels": self.configured_channels(),
            "ntfy_configured": bool(self.ntfy_url),
            "ntfy_auth": bool(self.ntfy_token),
            "lark_configured": bool(self.lark_webhook_url),
            "lark_signed": bool(self.lark_webhook_secret),
            "webhook_configured": bool(self.webhook_url),
            "webhook_signed": bool(self.webhook_secret),
            "control_plane_url": self.control_plane_url or None,
            "heartbeat_configured": bool(self.heartbeat_url),
            "heartbeat_interval_sec": self.heartbeat_interval_sec,
        }


def load_notify_config(
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> NotifyConfig:
    """Load notification config from optional TOML file + environment overrides."""
    environ = env if env is not None else os.environ
    raw: dict[str, Any] = {}
    path = config_path if config_path is not None else DEFAULT_NOTIFY_CONFIG_PATH
    if path.is_file():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        section = data.get("notifications") if isinstance(data.get("notifications"), dict) else data
        if isinstance(section, dict):
            raw.update(section)

    def _pick(env_key: str, toml_key: str, default: str = "") -> str:
        ev = (environ.get(env_key) or "").strip()
        if ev:
            return ev
        tv = raw.get(toml_key)
        return str(tv).strip() if tv is not None else default

    raw_hb_int = _pick("KAPI_HEARTBEAT_INTERVAL_SEC", "heartbeat_interval_sec", "60")
    try:
        hb_interval = max(10.0, float(raw_hb_int))
    except ValueError:
        hb_interval = 60.0

    raw_timeout = _pick("KAPI_NOTIFY_TIMEOUT_SEC", "timeout_sec", "10")
    try:
        timeout_s = max(1.0, min(60.0, float(raw_timeout)))
    except ValueError:
        timeout_s = 10.0

    cp_url = _validate_http_url(_pick("KAPI_CONTROL_PLANE_URL", "control_plane_url"), field_name="control_plane")
    if cp_url and ("?" in cp_url or "#" in cp_url):
        # Strip query/fragment defensively so no caller can accidentally embed tokens in Click URLs.
        parsed_cp = urllib.parse.urlparse(cp_url)
        cp_url = urllib.parse.urlunparse((parsed_cp.scheme, parsed_cp.netloc, parsed_cp.path, "", "", ""))

    return NotifyConfig(
        ntfy_url=_validate_http_url(_pick("KAPI_NTFY_URL", "ntfy_url"), field_name="ntfy"),
        ntfy_token=_pick("KAPI_NTFY_TOKEN", "ntfy_token"),
        lark_webhook_url=_validate_http_url(_pick("KAPI_LARK_WEBHOOK_URL", "lark_webhook_url"), field_name="lark_webhook"),
        lark_webhook_secret=_pick("KAPI_LARK_WEBHOOK_SECRET", "lark_webhook_secret"),
        webhook_url=_validate_http_url(_pick("KAPI_WEBHOOK_URL", "webhook_url"), field_name="webhook"),
        webhook_secret=_pick("KAPI_WEBHOOK_SECRET", "webhook_secret"),
        control_plane_url=cp_url,
        heartbeat_url=_validate_http_url(_pick("KAPI_HEARTBEAT_URL", "heartbeat_url"), field_name="heartbeat"),
        heartbeat_interval_sec=hb_interval,
        timeout_sec=timeout_s,
    )


def _format_event_message(store: KapiStore | None, event: dict[str, Any]) -> dict[str, Any]:
    """Render a safe, redacted notification summary strictly from trusted structured fields."""
    kind = str(event.get("event_kind") or "kapi.event")
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    gid = str(event.get("goal_id") or payload.get("goal_id") or "")
    aid = str(event.get("approval_id") or payload.get("approval_id") or "")

    goal_title = str(payload.get("title") or "")
    phase = str(payload.get("phase") or "")
    revision = payload.get("revision")
    blocked_code = str(payload.get("blocked_code") or "")
    spend_line = ""
    if store is not None and gid:
        try:
            g = store.get_goal(gid)
            goal_title = str(g.get("title") or goal_title)
            phase = str(g.get("phase") or phase)
            revision = g.get("revision", revision)
            blocked_code = str(g.get("blocked_code") or blocked_code)
            snap = store.get_budget_snapshot(gid)
            spend_line = f"${snap.total_used_usd:.2f} / ${snap.total_budget_usd:.2f}"
        except NotFoundError:
            pass

    safe_goal_title = _redact_text(goal_title or gid or "Kapi Goal", max_len=120)
    if kind == "approval.pending":
        apr_kind = _redact_text(str(payload.get("kind") or "approval"), max_len=60)
        apr_title = _redact_text(str(payload.get("title") or "Human approval required"), max_len=160)
        subject = f"[Kapi Approval] {safe_goal_title} ({apr_kind})"
        priority = "high"
        tags = "rotating_light,kapi"
        lines = [
            f"Goal: {safe_goal_title} ({gid})",
            f"Phase: {phase or 'needs_human'} · rev={revision}",
            f"Approval: {aid} [{apr_kind}]",
            f"Action: {apr_title}",
        ]
    elif kind == "goal.verified":
        subject = f"[Kapi Verified] {safe_goal_title}"
        priority = "default"
        tags = "white_check_mark,kapi"
        lines = [
            f"Goal: {safe_goal_title} ({gid})",
            f"Phase: verified · rev={revision}",
        ]
    else:
        subject = f"[Kapi {phase or kind}] {safe_goal_title}"
        priority = "high" if kind in ("goal.needs_human", "goal.paused_budget", "goal.blocked", "goal.aborted") else "default"
        tags = "warning,kapi"
        lines = [
            f"Goal: {safe_goal_title} ({gid})",
            f"Phase: {phase or kind} · rev={revision}",
        ]
        if blocked_code:
            lines.append(f"Reason: {_redact_text(blocked_code, max_len=120)}")

    if spend_line:
        lines.append(f"Spend: {spend_line}")

    return {
        "outbox_id": str(event.get("outbox_id") or ""),
        "event_kind": kind,
        "goal_id": gid,
        "approval_id": aid or None,
        "revision": revision,
        "phase": phase,
        "subject": _sanitize_header_value(subject, max_len=160),
        "body": "\n".join(lines),
        "priority": priority,
        "tags": tags,
    }


def _default_opener(req: urllib.request.Request, timeout: float) -> tuple[int, str]:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        code = int(getattr(resp, "status", 200))
        body = resp.read(2048).decode("utf-8", errors="replace")
        return code, body


def _lark_sign(timestamp_str: str, secret: str) -> str:
    string_to_sign = f"{timestamp_str}\n{secret}".encode("utf-8")
    digest = hmac.new(string_to_sign, b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def send_ntfy(
    cfg: NotifyConfig,
    msg: dict[str, Any],
    *,
    opener: Callable[[urllib.request.Request, float], tuple[int, str]] = _default_opener,
) -> dict[str, Any]:
    if not cfg.ntfy_url:
        raise ValueError("ntfy_url not configured")
    headers: dict[str, str] = {
        "Title": _sanitize_header_value(msg["subject"], max_len=160),
        "Priority": str(msg.get("priority") or "default"),
        "Tags": str(msg.get("tags") or "kapi"),
        "Content-Type": "text/plain; charset=utf-8",
    }
    if cfg.ntfy_token:
        headers["Authorization"] = f"Bearer {cfg.ntfy_token}"
    if cfg.control_plane_url:
        headers["Click"] = cfg.control_plane_url
    req = urllib.request.Request(
        cfg.ntfy_url,
        data=str(msg["body"]).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    code, _ = opener(req, cfg.timeout_sec)
    if code < 200 or code >= 300:
        raise RuntimeError(f"ntfy_http_{code}")
    return {"channel": "ntfy", "ok": True, "status": code}


def send_lark_webhook(
    cfg: NotifyConfig,
    msg: dict[str, Any],
    *,
    now_ts: float | None = None,
    opener: Callable[[urllib.request.Request, float], tuple[int, str]] = _default_opener,
) -> dict[str, Any]:
    if not cfg.lark_webhook_url:
        raise ValueError("lark_webhook_url not configured")
    header_template = "green" if msg.get("event_kind") == "goal.verified" else (
        "red" if msg.get("priority") == "high" else "blue"
    )
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": str(msg["body"])},
    ]
    if cfg.control_plane_url:
        elements.append({
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "Open Kapi Control Plane"},
                    "type": "primary",
                    "url": cfg.control_plane_url,
                }
            ],
        })
    body_obj: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": str(msg["subject"])},
                "template": header_template,
            },
            "elements": elements,
        },
    }
    if cfg.lark_webhook_secret:
        ts_str = str(int(now_ts if now_ts is not None else time.time()))
        body_obj["timestamp"] = ts_str
        body_obj["sign"] = _lark_sign(ts_str, cfg.lark_webhook_secret)
    raw_bytes = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        cfg.lark_webhook_url,
        data=raw_bytes,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    code, resp_text = opener(req, cfg.timeout_sec)
    if code < 200 or code >= 300:
        raise RuntimeError(f"lark_http_{code}")
    if resp_text.strip():
        try:
            parsed = json.loads(resp_text)
            if isinstance(parsed, dict):
                if parsed.get("code") not in (None, 0):
                    raise RuntimeError(f"lark_api_error:{parsed.get('code')}")
                if parsed.get("StatusCode") not in (None, 0):
                    raise RuntimeError(f"lark_api_error:{parsed.get('StatusCode')}")
        except json.JSONDecodeError:
            pass
    return {"channel": "lark", "ok": True, "status": code}


def send_generic_webhook(
    cfg: NotifyConfig,
    msg: dict[str, Any],
    *,
    opener: Callable[[urllib.request.Request, float], tuple[int, str]] = _default_opener,
) -> dict[str, Any]:
    if not cfg.webhook_url:
        raise ValueError("webhook_url not configured")
    payload = {
        "outbox_id": msg.get("outbox_id"),
        "event_kind": msg.get("event_kind"),
        "goal_id": msg.get("goal_id"),
        "approval_id": msg.get("approval_id"),
        "phase": msg.get("phase"),
        "revision": msg.get("revision"),
        "subject": msg.get("subject"),
        "body": msg.get("body"),
        "control_plane_url": cfg.control_plane_url or None,
    }
    raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers: dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
        "X-Kapi-Event-Id": str(msg.get("outbox_id") or ""),
    }
    if cfg.webhook_secret:
        sig = hmac.new(cfg.webhook_secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
        headers["X-Kapi-Signature-256"] = f"sha256={sig}"
    req = urllib.request.Request(cfg.webhook_url, data=raw_bytes, headers=headers, method="POST")
    code, _ = opener(req, cfg.timeout_sec)
    if code < 200 or code >= 300:
        raise RuntimeError(f"webhook_http_{code}")
    return {"channel": "webhook", "ok": True, "status": code}


def deliver_message(
    cfg: NotifyConfig,
    msg: dict[str, Any],
    *,
    now_ts: float | None = None,
    opener: Callable[[urllib.request.Request, float], tuple[int, str]] = _default_opener,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Deliver a formatted message to all configured channels. Returns `(all_ok, results, err_summary)`."""
    results: list[dict[str, Any]] = []
    errors: list[str] = []
    for name, fn in (
        ("ntfy", lambda: send_ntfy(cfg, msg, opener=opener)),
        ("lark", lambda: send_lark_webhook(cfg, msg, now_ts=now_ts, opener=opener)),
        ("webhook", lambda: send_generic_webhook(cfg, msg, opener=opener)),
    ):
        if name == "ntfy" and not cfg.ntfy_url:
            continue
        if name == "lark" and not cfg.lark_webhook_url:
            continue
        if name == "webhook" and not cfg.webhook_url:
            continue
        try:
            results.append(fn())
        except Exception as exc:
            err_s = _redact_text(f"{name}:{type(exc).__name__}:{exc}", max_len=180)
            errors.append(err_s)
            results.append({"channel": name, "ok": False, "error": err_s})
    return (len(errors) == 0 and len(results) > 0), results, "; ".join(errors)


def drain_outbox(
    store: KapiStore,
    cfg: NotifyConfig,
    *,
    limit: int = 20,
    max_attempts: int = 12,
    now_ts: float | None = None,
    opener: Callable[[urllib.request.Request, float], tuple[int, str]] = _default_opener,
) -> dict[str, Any]:
    """Claim and deliver due outbox records with coalescing & exponential backoff."""
    if not cfg.has_channels():
        return {"ok": True, "skipped": "no_channels_configured", "claimed": 0, "sent": 0, "retried": 0}
    claimed = store.claim_due_notifications(limit=limit, now_ts=now_ts)
    if not claimed:
        return {"ok": True, "claimed": 0, "sent": 0, "retried": 0}

    # Deliver approval.pending rows BEFORE bare phase-change rows so redundant
    # goal.needs_human/goal.paused_budget notifications coalesce cleanly when the approval succeeds.
    approvals_first = sorted(
        claimed,
        key=lambda r: (0 if r.get("event_kind") == "approval.pending" else 1, float(r.get("created_at") or 0.0)),
    )
    delivered_approval_goals: set[str] = set()
    sent_count = 0
    retried_count = 0
    coalesced_count = 0

    for row in approvals_first:
        oid = str(row["outbox_id"])
        ltok = str(row["lease_token"])
        ekind = str(row["event_kind"])
        gid = str(row["goal_id"])
        if ekind in ("goal.needs_human", "goal.paused_budget", "goal.blocked") and gid in delivered_approval_goals:
            if store.mark_notification_sent(oid, lease_token=ltok, now_ts=now_ts):
                coalesced_count += 1
            continue
        msg = _format_event_message(store, row)
        ok, _res, err_summary = deliver_message(cfg, msg, now_ts=now_ts, opener=opener)
        if ok:
            if store.mark_notification_sent(oid, lease_token=ltok, now_ts=now_ts):
                sent_count += 1
                if ekind == "approval.pending":
                    delivered_approval_goals.add(gid)
        else:
            delay = min(300.0, 5.0 * (2 ** max(0, int(row.get("attempts") or 1) - 1)))
            store.mark_notification_retry(
                oid,
                lease_token=ltok,
                error=err_summary or "delivery_failed",
                retry_delay_sec=delay,
                max_attempts=max_attempts,
                now_ts=now_ts,
            )
            retried_count += 1

    return {
        "ok": True,
        "claimed": len(claimed),
        "sent": sent_count,
        "coalesced": coalesced_count,
        "retried": retried_count,
    }


def send_heartbeat(
    cfg: NotifyConfig,
    *,
    opener: Callable[[urllib.request.Request, float], tuple[int, str]] = _default_opener,
) -> dict[str, Any]:
    """Ping external Dead Man's Switch monitor (Healthchecks / Uptime Kuma)."""
    if not cfg.heartbeat_url:
        return {"ok": True, "skipped": "no_heartbeat_url"}
    req = urllib.request.Request(
        cfg.heartbeat_url,
        headers={"User-Agent": "kapi-daemon-heartbeat/1.3"},
        method="GET",
    )
    try:
        code, _ = opener(req, cfg.timeout_sec)
        return {"ok": 200 <= code < 300, "status": code}
    except Exception as exc:
        return {"ok": False, "error": _redact_text(f"{type(exc).__name__}:{exc}", max_len=160)}


class HeartbeatMonitor:
    """Rate-limited Dead Man's Switch pinger safe to call on every daemon tick."""

    def __init__(
        self,
        cfg: NotifyConfig,
        *,
        opener: Callable[[urllib.request.Request, float], tuple[int, str]] = _default_opener,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg
        self.opener = opener
        self.clock = clock
        self._last_ping: float | None = None

    def maybe_ping(self) -> dict[str, Any] | None:
        if not self.cfg.heartbeat_url:
            return None
        now = self.clock()
        if self._last_ping is not None and (now - self._last_ping) < self.cfg.heartbeat_interval_sec:
            return None
        self._last_ping = now
        return send_heartbeat(self.cfg, opener=self.opener)
