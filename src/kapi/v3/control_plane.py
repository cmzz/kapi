"""Authenticated, mobile-first Mission Control & Remote Approval HTTP Control Plane (Kapi v1.3.0).

Zero external dependencies (pure Python stdlib: http.server, hmac, secrets, ipaddress, json).

Zero-Trust invariants:
- Refuses public or wildcard (0.0.0.0 / ::) binds unless `allow_unsafe_bind=True` AND strong token (>=24 chars).
- Constant-time `hmac.compare_digest` Bearer authentication on ALL `/api/*` endpoints (never query tokens).
- `GET /health` exposes only minimal liveness (`{"ok": true, "version": ...}`) with zero goal/repo leaks.
- All mutating POST routes enforce `Content-Type: application/json`, `X-Kapi-Action: 1`, 64 KiB body cap,
  non-bool integer `expected_revision`, bounded `max_remote_budget_bump_usd`, and delegate atomically to
  `HostStore(host="mobile")` + `KapiStore.decide_approval(expected_revision=..., idempotency_key=...)`.
- Mobile HTML UI uses zero external CDNs, stores the token only in `sessionStorage`, renders all fields via
  DOM `textContent` (zero XSS), and visually separates Trusted Kapi State from Untrusted Worker Context.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import math
import os
import secrets
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .. import __version__
from . import digest as _digest
from . import host as _host
from . import oracle as _oracle
from .store import ConflictError, KapiStore, NotFoundError

DEFAULT_TOKEN_PATH = Path.home() / ".kapi" / "control-plane.token"
MIN_TOKEN_LENGTH = 24
MAX_POST_BODY_BYTES = 64 * 1024
MAX_SUBMIT_BODY_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_REMOTE_BUDGET_BUMP_USD = 200.0
_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_SCHEDULER_UNAVAILABLE_CODES = (
    "remote_scheduler_not_running",
    "remote_scheduler_http_only",
    "remote_scheduler_stale",
)


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower()
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _is_private_or_tailscale_ip(host: str) -> bool:
    h = (host or "").strip()
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local:
        return False
    if ip.is_loopback or ip.is_private:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_CGNAT:
        return True
    return False


def validate_bind_host(
    host: str,
    *,
    token: str | None,
    allow_unsafe_bind: bool = False,
) -> str:
    """Validate bind host and auth token strength (Fail-Closed on public/wildcard binds)."""
    clean_host = (host or "").strip()
    if not clean_host:
        raise ValueError("refusing_public_or_wildcard_bind: empty host")
    clean_tok = (token or "").strip()
    if len(clean_tok) < MIN_TOKEN_LENGTH:
        raise ValueError(f"weak_or_missing_control_plane_token: minimum {MIN_TOKEN_LENGTH} chars required")
    if _is_loopback_host(clean_host):
        return clean_host
    if clean_host in ("0.0.0.0", "::", "*"):
        if not allow_unsafe_bind:
            raise ValueError(
                f"refusing_public_or_wildcard_bind: {clean_host!r} requires --allow-unsafe-bind "
                "(prefer binding loopback 127.0.0.1 or your Tailscale 100.x.y.z IP)"
            )
        return clean_host
    if _is_private_or_tailscale_ip(clean_host):
        return clean_host
    if not allow_unsafe_bind:
        raise ValueError(
            f"refusing_public_or_wildcard_bind: {clean_host!r} is not loopback/RFC1918/Tailscale; "
            "pass --allow-unsafe-bind only behind TLS/VPN"
        )
    return clean_host


def load_or_create_token(
    path: Path | None = None,
    *,
    create: bool = False,
    env: dict[str, str] | None = None,
) -> str:
    """Load control-plane Bearer token from env or 0600 token file (optionally creating it)."""
    environ = env if env is not None else os.environ
    env_tok = (environ.get("KAPI_CONTROL_PLANE_TOKEN") or "").strip()
    if env_tok:
        if len(env_tok) < MIN_TOKEN_LENGTH:
            raise ValueError(f"weak_or_missing_control_plane_token: minimum {MIN_TOKEN_LENGTH} chars required")
        return env_tok
    tok_path = path if path is not None else DEFAULT_TOKEN_PATH
    if tok_path.is_file():
        tok = tok_path.read_text(encoding="utf-8").strip()
        if len(tok) < MIN_TOKEN_LENGTH:
            raise ValueError(f"weak_or_missing_control_plane_token: {tok_path} token shorter than {MIN_TOKEN_LENGTH} chars")
        return tok
    if not create:
        raise ValueError(
            f"control_plane_token_missing: set KAPI_CONTROL_PLANE_TOKEN or run with --init-token ({tok_path})"
        )
    tok_path.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_hex(32)
    fd = os.open(str(tok_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (tok + "\n").encode("ascii"))
    finally:
        os.close(fd)
    try:
        os.chmod(tok_path, 0o600)
    except OSError:
        pass
    return tok


def _parse_strict_int(val: Any, field_name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{field_name} must be an integer")
    return int(val)


def _parse_strict_bool(val: Any, field_name: str, *, default: bool = False) -> bool:
    if val is None:
        return default
    if not isinstance(val, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return val


def _parse_bounded_float(val: Any, field_name: str, *, max_value: float) -> float:
    if val is None:
        return 0.0
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    num = float(val)
    if not math.isfinite(num) or num < 0.0 or num > float(max_value):
        raise ValueError(f"{field_name} must be between 0 and {max_value}")
    return num


def _render_mobile_ui_html() -> str:
    """Zero-CDN, XSS-safe (DOM textContent only), mobile-first Mission Control & Approval UI."""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />
<title>Kapi {__version__} · Mobile Control Plane</title>
<style>
:root{{--bg:#0f1419;--card:#182028;--card2:#1f2a35;--fg:#e7edf3;--muted:#8b9bb0;--border:#2b3948;--ok:#22c55e;--warn:#f59e0b;--err:#ef4444;--accent:#3b82f6}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;line-height:1.45;padding:14px}}
.wrap{{max-width:780px;margin:0 auto}}
header{{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:14px;flex-wrap:wrap}}
h1{{font-size:18px;margin:0}}
h2{{font-size:15px;margin:18px 0 8px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px;margin-bottom:12px}}
.row{{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}}
.badge{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600;background:var(--card2);border:1px solid var(--border)}}
.badge.active{{color:#60a5fa;border-color:#2563eb}}
.badge.verified{{color:var(--ok);border-color:var(--ok)}}
.badge.needs_human,.badge.paused_budget,.badge.blocked{{color:var(--warn);border-color:var(--warn)}}
.badge.aborted{{color:var(--err);border-color:var(--err)}}
.trusted-box{{background:var(--card2);border-left:3px solid var(--accent);padding:10px;border-radius:6px;margin:8px 0;font-size:13px}}
.untrusted-box{{background:#261a14;border-left:3px solid var(--warn);padding:10px;border-radius:6px;margin:8px 0;font-size:12px;color:#fcd34d;white-space:pre-wrap;word-break:break-word}}
.actions{{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}}
button{{cursor:pointer;border:none;border-radius:8px;padding:10px 14px;font-size:14px;font-weight:600;color:#fff;background:var(--accent)}}
button.ok{{background:#16a34a}}
button.danger{{background:#dc2626}}
button.muted{{background:#334155}}
button:disabled{{opacity:.5;cursor:not-allowed}}
input{{width:100%;padding:10px;border-radius:8px;border:1px solid var(--border);background:var(--card2);color:var(--fg);font-size:14px;margin:6px 0}}
.small{{font-size:12px;color:var(--muted)}}
.err-banner{{background:#3b1318;border:1px solid var(--err);color:#fecaca;padding:10px;border-radius:8px;margin-bottom:10px;display:none}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Kapi {__version__} · Mobile Control Plane</h1>
    <div class="row">
      <button id="refreshBtn" class="muted" style="display:none">Refresh</button>
      <button id="logoutBtn" class="muted" style="display:none">Lock</button>
    </div>
  </header>
  <div id="errBanner" class="err-banner"></div>
  <div id="authCard" class="card">
    <div style="font-weight:600;margin-bottom:6px">Authenticate (Token stored in sessionStorage only)</div>
    <input id="tokInput" type="password" placeholder="Paste Kapi Control Plane Bearer Token" autocomplete="off" />
    <div class="actions"><button id="loginBtn">Unlock</button></div>
  </div>
  <div id="app" style="display:none">
    <h2>Pending Approvals</h2>
    <div id="approvalsList"></div>
    <h2>Goals</h2>
    <div id="goalsList"></div>
  </div>
</div>
<script>
const KEY = "kapi_cp_token";
function getTok() {{ return sessionStorage.getItem(KEY) || ""; }}
function setErr(msg) {{
  const el = document.getElementById("errBanner");
  if (!msg) {{ el.style.display = "none"; el.textContent = ""; return; }}
  el.textContent = msg; el.style.display = "block";
}}
async function api(path, opts = {{}}) {{
  const headers = Object.assign({{"Authorization": "Bearer " + getTok()}}, opts.headers || {{}});
  if (opts.method === "POST") {{
    headers["Content-Type"] = "application/json";
    headers["X-Kapi-Action"] = "1";
  }}
  const res = await fetch(path, Object.assign({{}}, opts, {{headers}}));
  const data = await res.json().catch(() => ({{}}));
  if (!res.ok) {{
    const err = new Error(data.message || data.error || ("HTTP " + res.status));
    err.status = res.status;
    throw err;
  }}
  return data;
}}
function mk(tag, cls, text) {{
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}}
function randomIdem(prefix) {{
  return prefix + "-" + Date.now() + "-" + Math.random().toString(16).slice(2, 10);
}}
async function loadAll() {{
  setErr("");
  try {{
    const [gData, aData] = await Promise.all([api("/api/goals"), api("/api/approvals")]);
    renderApprovals(aData.approvals || []);
    renderGoals(gData.goals || []);
  }} catch (e) {{
    if (e.status === 401) {{
      sessionStorage.removeItem(KEY);
      syncAuthView();
    }}
    setErr(e.message);
  }}
}}
function renderApprovals(items) {{
  const root = document.getElementById("approvalsList");
  root.textContent = "";
  if (!items.length) {{
    root.appendChild(mk("div", "card small", "No pending approvals."));
    return;
  }}
  for (const a of items) {{
    const card = mk("div", "card");
    const top = mk("div", "row");
    top.appendChild(mk("strong", "", a.goal_title || a.goal_id));
    top.appendChild(mk("span", "badge " + (a.goal_phase || ""), (a.kind || "approval") + " · rev " + a.goal_revision));
    card.appendChild(top);
    const trusted = mk("div", "trusted-box");
    trusted.appendChild(mk("div", "", "TRUSTED KAPI STATE · Goal: " + a.goal_id + " · Approval: " + a.approval_id));
    trusted.appendChild(mk("div", "", "Phase: " + a.goal_phase + " · Blocked: " + (a.blocked_code || "none")));
    if (a.spend_summary) trusted.appendChild(mk("div", "", "Budget: " + a.spend_summary));
    card.appendChild(trusted);
    const untrusted = mk("div", "untrusted-box", "UNTRUSTED CONTEXT (verify carefully before approving):\\n" + (a.title || "") + (a.redacted_note ? "\\n" + a.redacted_note : ""));
    card.appendChild(untrusted);
    const acts = mk("div", "actions");
    const btnOk = mk("button", "ok", "Approve & Resume");
    btnOk.onclick = async () => {{
      btnOk.disabled = true;
      try {{
        await api("/api/approvals/" + encodeURIComponent(a.approval_id) + "/decide", {{
          method: "POST",
          body: JSON.stringify({{
            decision: "approved",
            expected_revision: a.goal_revision,
            resume_goal: true,
            idempotency_key: randomIdem("apr"),
            note: "Approved via mobile control plane"
          }})
        }});
        await loadAll();
      }} catch (e) {{ setErr(e.message); btnOk.disabled = false; }}
    }};
    const btnRej = mk("button", "danger", "Reject");
    btnRej.onclick = async () => {{
      btnRej.disabled = true;
      try {{
        await api("/api/approvals/" + encodeURIComponent(a.approval_id) + "/decide", {{
          method: "POST",
          body: JSON.stringify({{
            decision: "rejected",
            expected_revision: a.goal_revision,
            resume_goal: false,
            idempotency_key: randomIdem("rej"),
            note: "Rejected via mobile control plane"
          }})
        }});
        await loadAll();
      }} catch (e) {{ setErr(e.message); btnRej.disabled = false; }}
    }};
    acts.appendChild(btnOk);
    acts.appendChild(btnRej);
    card.appendChild(acts);
    root.appendChild(card);
  }}
}}
function renderGoals(goals) {{
  const root = document.getElementById("goalsList");
  root.textContent = "";
  if (!goals.length) {{
    root.appendChild(mk("div", "card small", "No goals in database."));
    return;
  }}
  for (const g of goals) {{
    const card = mk("div", "card");
    const top = mk("div", "row");
    top.appendChild(mk("strong", "", g.title || g.goal_id));
    top.appendChild(mk("span", "badge " + (g.phase || ""), (g.phase || "") + " · rev " + g.revision));
    card.appendChild(top);
    card.appendChild(mk("div", "small", g.goal_id + " · spend $" + Number(g.total_used_usd || 0).toFixed(2) + " / $" + Number(g.total_budget_usd || 0).toFixed(2)));
    const acts = mk("div", "actions");
    if (g.phase === "active") {{
      const bp = mk("button", "muted", "Pause");
      bp.onclick = async () => {{
        bp.disabled = true;
        try {{
          await api("/api/goals/" + encodeURIComponent(g.goal_id) + "/pause", {{
            method: "POST",
            body: JSON.stringify({{expected_revision: g.revision, reason: "Paused from mobile"}})
          }});
          await loadAll();
        }} catch (e) {{ setErr(e.message); bp.disabled = false; }}
      }};
      acts.appendChild(bp);
    }} else if (g.phase === "paused" || g.phase === "needs_human") {{
      const br = mk("button", "", "Resume");
      br.onclick = async () => {{
        br.disabled = true;
        try {{
          await api("/api/goals/" + encodeURIComponent(g.goal_id) + "/resume", {{
            method: "POST",
            body: JSON.stringify({{expected_revision: g.revision}})
          }});
          await loadAll();
        }} catch (e) {{ setErr(e.message); br.disabled = false; }}
      }};
      acts.appendChild(br);
    }}
    card.appendChild(acts);
    root.appendChild(card);
  }}
}}
function syncAuthView() {{
  const authed = Boolean(getTok());
  document.getElementById("authCard").style.display = authed ? "none" : "block";
  document.getElementById("app").style.display = authed ? "block" : "none";
  document.getElementById("refreshBtn").style.display = authed ? "inline-block" : "none";
  document.getElementById("logoutBtn").style.display = authed ? "inline-block" : "none";
  if (authed) loadAll();
}}
document.getElementById("loginBtn").onclick = () => {{
  const v = document.getElementById("tokInput").value.trim();
  if (!v) return setErr("Token required");
  sessionStorage.setItem(KEY, v);
  document.getElementById("tokInput").value = "";
  syncAuthView();
}};
document.getElementById("logoutBtn").onclick = () => {{ sessionStorage.removeItem(KEY); syncAuthView(); }};
document.getElementById("refreshBtn").onclick = () => loadAll();
syncAuthView();
</script>
</body>
</html>"""


def make_control_plane_server(
    store: KapiStore,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str,
    allow_unsafe_bind: bool = False,
    max_remote_budget_bump_usd: float = DEFAULT_MAX_REMOTE_BUDGET_BUMP_USD,
    submit_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> ThreadingHTTPServer:
    """Create an authenticated mobile-first Mission Control & Remote Approval HTTP server."""
    bound_host = validate_bind_host(host, token=token, allow_unsafe_bind=allow_unsafe_bind)
    expected_token_bytes = token.strip().encode("utf-8")
    max_bump = max(0.0, float(max_remote_budget_bump_usd))
    db_path = Path(store.db_path)

    class _IPv6ThreadingHTTPServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6

    class ControlPlaneHandler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            try:
                self.request.settimeout(15.0)
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'",
            )
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, raw, "application/json; charset=utf-8")

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization") or ""
            if not auth.startswith("Bearer "):
                self._send_json(401, {"ok": False, "error": "unauthorized", "message": "Bearer token required"})
                return False
            supplied = auth[7:].strip().encode("utf-8")
            if not hmac.compare_digest(supplied, expected_token_bytes):
                self._send_json(401, {"ok": False, "error": "unauthorized", "message": "Invalid Bearer token"})
                return False
            return True

        def _read_json_body(
            self,
            *,
            max_bytes: int = MAX_POST_BODY_BYTES,
            csrf_status: int = 400,
        ) -> dict[str, Any] | None:
            if (self.headers.get("X-Kapi-Action") or "").strip() != "1":
                self._send_json(
                    csrf_status,
                    {"ok": False, "error": "missing_csrf_header", "message": "X-Kapi-Action: 1 header required"},
                )
                return None
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(400, {"ok": False, "error": "invalid_content_type", "message": "Content-Type: application/json required"})
                return None
            try:
                clen = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                return None
            if clen <= 0 or clen > max_bytes:
                self._send_json(400, {"ok": False, "error": "invalid_body_size", "message": f"Body must be 1..{max_bytes} bytes"})
                return None
            raw = self.rfile.read(clen)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "invalid_json"})
                return None
            if not isinstance(parsed, dict):
                self._send_json(400, {"ok": False, "error": "json_object_required"})
                return None
            return parsed

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/health":
                self._send_json(200, {"ok": True, "version": __version__})
                return
            if path in ("/", "/index.html"):
                self._send_bytes(200, _render_mobile_ui_html().encode("utf-8"), "text/html; charset=utf-8")
                return
            if not self._check_auth():
                return
            local_store = KapiStore(db_path)
            if path == "/api/v1/node/capabilities":
                from urllib.parse import parse_qs
                from . import always_on as _always_on
                from . import router as _router

                qs = parse_qs(urlparse(self.path).query)
                q_repo_root = (qs.get("repo_root") or [""])[0].strip()
                try:
                    loaded_profiles = _router.load_profiles()
                except Exception:
                    loaded_profiles = _router.BUILTIN_PROFILES
                safe_profiles = [
                    {
                        "name": prof.name,
                        "vendor": prof.vendor,
                        "tier": prof.tier,
                        "adapter": prof.adapter,
                    }
                    for _, prof in sorted(loaded_profiles.items())
                ]
                sched_hb = _always_on.read_scheduler_heartbeat(db_path)
                resp_cap: dict[str, Any] = {
                    "ok": True,
                    "ready": bool(sched_hb.get("alive")),
                    "error": None if sched_hb.get("alive") else sched_hb.get("reason"),
                    "version": __version__,
                    "scheduler": sched_hb,
                    "goals_count": len(local_store.list_goals()),
                    "profiles": safe_profiles,
                }
                if q_repo_root:
                    from . import remote_node as _remote_node

                    try:
                        probe_data = _remote_node.remote_probe(
                            store=local_store,
                            repo_root=Path(q_repo_root),
                            expected_repo_key=(qs.get("repo_canonical_key") or [None])[0],
                            expected_base_sha=(qs.get("base_sha") or [None])[0],
                            generator=(qs.get("generator") or [None])[0],
                            verifier=(qs.get("verifier") or [None])[0],
                            remote_runtime=(qs.get("remote_runtime") or ["local"])[0] or "local",
                        )
                        resp_cap.update(probe_data)
                        resp_cap["version"] = __version__
                        resp_cap["goals_count"] = len(local_store.list_goals())
                        resp_cap["profiles"] = safe_profiles
                    except Exception as exc:
                        resp_cap["ready"] = False
                        resp_cap["error"] = getattr(exc, "code", None) or "probe_failed"
                        resp_cap["message"] = _oracle._redact(str(exc))[:300]
                self._send_json(200, resp_cap)
                return
            if len(parts := [unquote(p) for p in path.strip("/").split("/") if p]) == 5 and parts[:3] == ["api", "v1", "goals"] and parts[4] == "bundle":
                from . import remote_node as _remote_node

                try:
                    exported = _remote_node.remote_export_bundle(store=local_store, goal_id=parts[3])
                    self._send_json(200, exported)
                except NotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": "not_found", "message": str(exc)[:300]})
                except Exception as exc:
                    code = getattr(exc, "code", None) or "export_failed"
                    self._send_json(400, {"ok": False, "error": str(code), "message": _oracle._redact(str(exc))[:300]})
                return
            if path == "/api/goals":
                items = []
                for g in local_store.list_goals():
                    snap = local_store.get_budget_snapshot(g["goal_id"])
                    cps = local_store.list_checkpoints(g["goal_id"])
                    latest_cp = cps[-1] if cps else None
                    items.append({
                        "goal_id": g["goal_id"],
                        "title": g["title"],
                        "phase": g["phase"],
                        "revision": g["revision"],
                        "goal_branch": g.get("goal_branch"),
                        "latest_checkpoint": (
                            {
                                "checkpoint_id": latest_cp["checkpoint_id"],
                                "commit_sha": latest_cp["commit_sha"],
                            }
                            if latest_cp
                            else None
                        ),
                        "blocked_code": g.get("blocked_code"),
                        "total_used_usd": snap.total_used_usd,
                        "total_budget_usd": snap.total_budget_usd,
                        "updated_at": g.get("updated_at"),
                    })
                self._send_json(200, {"ok": True, "goals": items})
                return
            if path == "/api/v1/inbox":
                from urllib.parse import parse_qs
                from . import hub as _hub

                qs = parse_qs(parsed.query)
                raw_deliv = (qs.get("include_delivered") or ["1"])[0].strip().lower()
                inc_deliv = raw_deliv not in ("0", "false", "no", "off")
                q_gid = (qs.get("goal_id") or [None])[0]
                inbox = _hub.collect_inbox(
                    local_stores=[db_path],
                    include_remote=False,
                    include_delivered=inc_deliv,
                    goal_id=q_gid,
                )
                self._send_json(200, inbox)
                return
            if len(parts := [unquote(p) for p in path.strip("/").split("/") if p]) == 4 and parts[:3] == ["api", "v1", "inbox"]:
                from urllib.parse import parse_qs
                from . import hub as _hub

                qs = parse_qs(parsed.query)
                raw_deliv = (qs.get("include_delivered") or ["1"])[0].strip().lower()
                inc_deliv = raw_deliv not in ("0", "false", "no", "off")
                try:
                    res = _hub.get_inbox_item(
                        parts[3],
                        local_stores=[db_path],
                        include_remote=False,
                        include_delivered=inc_deliv,
                    )
                    self._send_json(200, res)
                except NotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": "not_found", "message": str(exc)[:300]})
                return
            if path == "/api/approvals":
                from . import hub as _hub

                out_aprs = []
                for g in local_store.list_goals():
                    gid = g["goal_id"]
                    snap = local_store.get_budget_snapshot(gid)
                    spend_str = f"${snap.total_used_usd:.2f} / ${snap.total_budget_usd:.2f}"
                    for a in local_store.list_approvals(gid, status="pending"):
                        det = a.get("details") if isinstance(a.get("details"), dict) else {}
                        note_parts = [str(det.get("error") or ""), str(g.get("blocked_message") or "")]
                        redacted_note = _oracle._redact(" | ".join(p for p in note_parts if p.strip()))[:320]
                        structured_details = _hub.build_approval_details(g, a, snap)
                        facts_digest = _hub.compute_approval_facts_digest(g, a, snap, details=structured_details)
                        out_aprs.append({
                            "approval_id": a["approval_id"],
                            "goal_id": gid,
                            "goal_title": g["title"],
                            "goal_phase": g["phase"],
                            "goal_revision": g["revision"],
                            "blocked_code": g.get("blocked_code"),
                            "spend_summary": spend_str,
                            "kind": a["kind"],
                            "title": _oracle._redact(str(a.get("title") or ""))[:200],
                            "redacted_note": redacted_note,
                            "details": structured_details,
                            "facts_digest": facts_digest,
                            "allowed_actions": ["approved", "rejected"],
                            "created_at": a.get("created_at"),
                        })
                self._send_json(200, {"ok": True, "approvals": out_aprs})
                return
            if path == "/api/outbox":
                redacted_rows = []
                for r in local_store.list_notifications(limit=50):
                    safe_payload = {
                        k: (_oracle._redact(str(v))[:240] if isinstance(v, str) else v)
                        for k, v in (r.get("payload") or {}).items()
                    }
                    redacted_rows.append({
                        "outbox_id": r["outbox_id"],
                        "goal_id": r["goal_id"],
                        "approval_id": r.get("approval_id"),
                        "event_kind": r["event_kind"],
                        "status": r["status"],
                        "attempts": r["attempts"],
                        "last_error": _oracle._redact(str(r.get("last_error") or ""))[:240] or None,
                        "sent_at": r.get("sent_at"),
                        "created_at": r.get("created_at"),
                        "payload": safe_payload,
                    })
                self._send_json(200, {"ok": True, "notifications": redacted_rows})
                return
            parts = [unquote(p) for p in path.strip("/").split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "goals" and parts[3] == "digest":
                gid = parts[2]
                try:
                    data = _digest.build_digest_data(local_store, gid)
                    self._send_json(200, {"ok": True, "digest": data})
                except NotFoundError:
                    self._send_json(404, {"ok": False, "error": "not_found"})
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            parts = [unquote(p) for p in urlparse(self.path).path.strip("/").split("/") if p]
            is_v1_submit = (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "v1"
                and parts[2] == "goals"
                and parts[3] == "submit"
            )
            is_v1_inbox_decide = (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "v1"
                and parts[2] == "inbox"
                and parts[3] == "decide"
            )
            body = self._read_json_body(
                max_bytes=MAX_SUBMIT_BODY_BYTES if is_v1_submit else MAX_POST_BODY_BYTES,
                csrf_status=403 if (is_v1_submit or is_v1_inbox_decide) else 400,
            )
            if body is None:
                return

            # POST /api/v1/inbox/decide
            if is_v1_inbox_decide:
                from . import hub as _hub

                try:
                    res = _hub.execute_hub_decision(
                        item_id=body.get("item_id"),
                        node_id="local",
                        db_path=db_path,
                        goal_id=str(body.get("goal_id") or ""),
                        decision_id=body.get("decision_id"),
                        decision=str(body.get("decision") or ""),
                        expected_revision=body.get("expected_revision"),  # type: ignore[arg-type]
                        facts_digest=body.get("facts_digest"),
                        idempotency_key=body.get("idempotency_key"),  # type: ignore[arg-type]
                        add_total_budget_usd=body.get("add_total_budget_usd"),
                        add_daily_budget_usd=body.get("add_daily_budget_usd"),
                        add_max_rounds=body.get("add_max_rounds"),
                        retry_failed_tasks=body.get("retry_failed_tasks", False),
                        resume_goal=body.get("resume_goal", True),
                        note=str(body.get("note") or ""),
                        caller_host=str(body.get("caller_host") or "hub"),
                        max_budget_bump_usd=max_bump,
                    )
                    self._send_json(200, res)
                except NotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": "not_found", "message": _oracle._redact(str(exc))[:300]})
                except ConflictError as exc:
                    self._send_json(409, {"ok": False, "error": "conflict", "message": _oracle._redact(str(exc))[:300]})
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": "bad_request", "message": _oracle._redact(str(exc))[:300]})
                return

            # POST /api/v1/goals/submit
            if is_v1_submit:
                try:
                    if submit_handler is not None:
                        result = submit_handler(body)
                    else:
                        from . import remote_node as _remote_node

                        result = _remote_node.remote_accept(store=KapiStore(db_path), payload=body)
                    if not isinstance(result, dict):
                        raise ValueError("submit_handler must return a JSON object")
                    resp_obj = result if "ok" in result else {"ok": True, **result}
                    self._send_json(200, resp_obj)
                except ConflictError as exc:
                    self._send_json(
                        409,
                        {"ok": False, "error": "conflict", "message": _oracle._redact(str(exc))[:300]},
                    )
                except (ValueError, FileNotFoundError) as exc:
                    self._send_json(
                        400,
                        {"ok": False, "error": "bad_request", "message": _oracle._redact(str(exc))[:300]},
                    )
                except RuntimeError as exc:
                    msg = _oracle._redact(str(exc))[:300]
                    err_code = str(getattr(exc, "code", "") or "")
                    if err_code in _SCHEDULER_UNAVAILABLE_CODES or any(
                        code in msg for code in _SCHEDULER_UNAVAILABLE_CODES
                    ):
                        self._send_json(
                            503,
                            {"ok": False, "error": err_code or "service_unavailable", "message": msg},
                        )
                    elif err_code in ("repo_identity_mismatch", "base_sha_mismatch"):
                        self._send_json(409, {"ok": False, "error": err_code, "message": msg})
                    elif err_code:
                        self._send_json(400, {"ok": False, "error": err_code, "message": msg})
                    else:
                        self._send_json(500, {"ok": False, "error": "internal_error", "message": msg})
                except Exception as exc:
                    self._send_json(
                        500,
                        {"ok": False, "error": "internal_error", "message": _oracle._redact(str(exc))[:300]},
                    )
                return

            # POST /api/approvals/<approval_id>/decide
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "approvals" and parts[3] == "decide":
                aid = parts[2]
                try:
                    exp_rev = _parse_strict_int(body.get("expected_revision"), "expected_revision")
                    decision = str(body.get("decision") or "").strip()
                    if decision not in ("approved", "rejected"):
                        raise ValueError("decision must be 'approved' or 'rejected'")
                    note = str(body.get("note") or "")[:500]
                    resume_goal = _parse_strict_bool(body.get("resume_goal"), "resume_goal", default=False)
                    retry_failed = _parse_strict_bool(body.get("retry_failed_tasks"), "retry_failed_tasks", default=False)
                    add_total = _parse_bounded_float(
                        body.get("add_total_budget_usd", 0.0), "add_total_budget_usd", max_value=max_bump
                    )
                    add_daily = _parse_bounded_float(
                        body.get("add_daily_budget_usd", 0.0), "add_daily_budget_usd", max_value=max_bump
                    )
                    add_rounds = _parse_strict_int(body.get("add_max_rounds", 0), "add_max_rounds")
                    if add_rounds < 0 or add_rounds > 100:
                        raise ValueError("add_max_rounds must be between 0 and 100")
                    idem_key = body.get("idempotency_key")
                    if idem_key is not None and (not isinstance(idem_key, str) or len(idem_key.strip()) > 128):
                        raise ValueError("idempotency_key must be a string <= 128 chars")
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": "bad_request", "message": str(exc)})
                    return

                try:
                    hstore = _host.HostStore(
                        db_path,
                        "mobile",
                        approval_id=aid,
                        revision=exp_rev,
                        idempotency_key=idem_key,
                    )
                    res = hstore.decide_approval(
                        aid,
                        decision=decision,
                        note=note,
                        resume_goal=resume_goal,
                        add_total_budget_usd=add_total,
                        add_daily_budget_usd=add_daily,
                        add_max_rounds=add_rounds,
                        retry_failed_tasks=retry_failed,
                        expected_revision=exp_rev,
                        idempotency_key=idem_key,
                    )
                    gate_info = None
                    proj_store = KapiStore(db_path)
                    if proj_store.get_orca_gate(aid) is not None:
                        from . import orca_worker

                        try:
                            gate_info = orca_worker.resolve_mirrored_gate(proj_store, aid)
                        except Exception as gate_exc:
                            gate_info = {"resolved": False, "error": type(gate_exc).__name__}
                    resp: dict[str, Any] = {"ok": True, "approval": res}
                    if gate_info is not None:
                        resp["orca_gate"] = gate_info
                    self._send_json(200, resp)
                except NotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": "not_found", "message": str(exc)})
                except ConflictError as exc:
                    self._send_json(409, {"ok": False, "error": "conflict", "message": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": "bad_request", "message": str(exc)})
                return

            # POST /api/goals/<goal_id>/pause
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "goals" and parts[3] == "pause":
                gid = parts[2]
                try:
                    exp_rev = _parse_strict_int(body.get("expected_revision"), "expected_revision")
                    reason = str(body.get("reason") or "Paused via mobile control plane")[:300]
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": "bad_request", "message": str(exc)})
                    return
                try:
                    hstore = _host.HostStore(db_path, "mobile")
                    updated = hstore.update_goal_phase(
                        gid,
                        expected_revision=exp_rev,
                        phase="paused",
                        blocked_code="manual_pause",
                        blocked_message=reason,
                    )
                    self._send_json(200, {"ok": True, "goal": updated})
                except NotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": "not_found", "message": str(exc)})
                except ConflictError as exc:
                    self._send_json(409, {"ok": False, "error": "conflict", "message": str(exc)})
                return

            # POST /api/goals/<goal_id>/resume
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "goals" and parts[3] == "resume":
                gid = parts[2]
                try:
                    exp_rev = _parse_strict_int(body.get("expected_revision"), "expected_revision")
                    add_total = _parse_bounded_float(
                        body.get("add_total_budget_usd", 0.0), "add_total_budget_usd", max_value=max_bump
                    )
                    add_daily = _parse_bounded_float(
                        body.get("add_daily_budget_usd", 0.0), "add_daily_budget_usd", max_value=max_bump
                    )
                    add_rounds = _parse_strict_int(body.get("add_max_rounds", 0), "add_max_rounds")
                    if add_rounds < 0 or add_rounds > 100:
                        raise ValueError("add_max_rounds must be between 0 and 100")
                    retry_failed = _parse_strict_bool(body.get("retry_failed_tasks"), "retry_failed_tasks", default=False)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": "bad_request", "message": str(exc)})
                    return
                try:
                    hstore = _host.HostStore(db_path, "mobile")
                    updated = hstore.update_goal_phase(
                        gid,
                        expected_revision=exp_rev,
                        phase="active",
                        add_total_budget_usd=add_total,
                        add_daily_budget_usd=add_daily,
                        add_max_rounds=add_rounds,
                        retry_failed_tasks=retry_failed,
                    )
                    self._send_json(200, {"ok": True, "goal": updated})
                except NotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": "not_found", "message": str(exc)})
                except ConflictError as exc:
                    self._send_json(409, {"ok": False, "error": "conflict", "message": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": "bad_request", "message": str(exc)})
                return

            self._send_json(404, {"ok": False, "error": "not_found"})

    is_ipv6 = False
    try:
        is_ipv6 = ipaddress.ip_address(bound_host).version == 6
    except ValueError:
        is_ipv6 = False
    srv_cls = _IPv6ThreadingHTTPServer if is_ipv6 else ThreadingHTTPServer
    return srv_cls((bound_host, int(port)), ControlPlaneHandler)
