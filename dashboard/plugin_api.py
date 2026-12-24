"""Quota Watch backend — mounted at ``/api/plugins/quota-watch/``.

Read-only live subscription-quota aggregation, per Hermes profile:

* ``GET /usage?profile=<name>&refresh=0`` — that profile's provider quota windows.
  Omitted ``profile`` = the profile this server runs in.
* ``GET /profiles`` — the profiles this backend can reach (local machine).
* ``GET /health`` — mount probe.

Every probe runs with the *target profile's* whole scope (``HERMES_HOME``
plus secrets) bound through ``hermes_constants``' context-local override and
``bind_profile_scope``, which is per-thread — so one
request can resolve another profile's credentials without touching the server's
own. Secrets are resolved in-process and never serialized: the wire carries
``configured``/``source`` labels only.
"""

from __future__ import annotations

import contextvars
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query

log = logging.getLogger(__name__)
router = APIRouter()

_CACHE_TTL_SECONDS = 60.0
_PROBE_TIMEOUT = 12.0
_MAX_WORKERS = 6
# How far back a provider's activity still counts as "active" (drives inclusion).
_ACTIVITY_WINDOW_DAYS = 30

_cache_lock = threading.Lock()
_cache: dict[str, Any] = {}


class _InflightBuild:
    """Coalesces concurrent ``/usage`` builds for the same profile (singleflight)."""

    __slots__ = ("event", "payload", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.payload: Optional[dict[str, Any]] = None
        self.error: Optional[BaseException] = None


_inflight: dict[str, _InflightBuild] = {}

_FALLBACK_LABELS = {
    "nous": "Nous Portal",
    "openrouter": "OpenRouter",
    "anthropic": "Anthropic",
    "openai-codex": "ChatGPT or Codex Subscription",
    "copilot": "GitHub Copilot",
    "gemini": "Google AI Studio",
    "zai": "Z.AI / GLM",
    "minimax": "MiniMax",
    "kimi-coding": "Kimi / Kimi Coding Plan",
    "deepseek": "DeepSeek",
    "xai": "xAI",
    "opencode-zen": "OpenCode Zen",
    "opencode-go": "OpenCode Go",
    "lmstudio": "LM Studio",
    "custom": "Custom endpoint",
    "claude-subscription-directsdk-experimental": "Claude Code (subscription)",
    "vibe-cli": "Mistral Vibe (CLI)",
    "mistral": "Mistral API",
    "antigravity-acp": "Antigravity ACP",
}

# Providers whose subscription quota can be read live.
_QUOTA_CAPABLE = frozenset({
    "anthropic", "openai-codex", "openrouter", "nous", "copilot",
    "opencode-go", "opencode-zen", "zai", "kimi-coding", "minimax", "deepseek",
    "claude-subscription-directsdk-experimental", "vibe-cli", "mistral",
    "antigravity-acp",
})

_ENV_HINTS = {
    "openrouter": "OPENROUTER_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "copilot": "COPILOT_GITHUB_TOKEN",
    "gemini": "GEMINI_API_KEY",
    "vertex": "GOOGLE_APPLICATION_CREDENTIALS",
    "xai": "XAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "zai": "GLM_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "kimi-coding": "KIMI_API_KEY",
    "opencode-zen": "OPENCODE_ZEN_API_KEY",
    "opencode-go": "OPENCODE_GO_API_KEY",
    "kilocode": "KILOCODE_API_KEY",
    "huggingface": "HF_TOKEN",
    "alibaba": "DASHSCOPE_API_KEY",
    "xiaomi": "XIAOMI_API_KEY",
    "nous": "NOUS_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "vibe-cli": "MISTRAL_VIBE_API_KEY",
}


# --------------------------------------------------------------------------
# Profile scoping
# --------------------------------------------------------------------------


def _run_in_home(home: Optional[Path], fn: Callable[[], Any]) -> Any:
    """Run ``fn`` with ``home``'s whole profile scope (home + secrets) bound.

    Binding the full scope, not just the home override, is what lets secret
    lookups work on a multiplexing gateway (``gateway.multiplex_profiles``),
    where they fail closed without a bound scope. ``home=None`` means the
    server's own profile. The scope lives in ContextVars, so it is
    thread-local: a request can resolve another profile's credentials/state
    without disturbing the server's own profile (and ThreadPoolExecutor
    workers do NOT inherit the caller's context, so every worker binds it
    itself).
    """
    try:
        from agent.runtime_scope import bind_profile_scope
    except Exception:  # noqa: BLE001
        return fn()
    with bind_profile_scope(home or _server_home()):
        return fn()


def _server_home() -> Path:
    from hermes_constants import get_process_hermes_home

    return Path(get_process_hermes_home())


_PLUGIN_ID = "quota-watch"


def _plugin_enabled_in(path: Path, plugin_id: str = _PLUGIN_ID) -> bool:
    """Whether the profile at ``path`` lists ``plugin_id`` in ``plugins.enabled``."""
    try:
        from hermes_yaml import safe_load

        with open(path / "config.yaml", encoding="utf-8-sig") as fh:
            cfg = safe_load(fh.read()) or {}
        plugins = cfg.get("plugins") or {}
        enabled = plugins.get("enabled")
        disabled = plugins.get("disabled")
        if isinstance(disabled, list) and plugin_id in disabled:
            return False  # plugins.disabled wins over plugins.enabled in Hermes
        return isinstance(enabled, list) and plugin_id in enabled
    except Exception:  # noqa: BLE001 - unreadable config means "not enabled"
        log.debug("could not read plugins.enabled for %s", path, exc_info=True)
        return False


def _profile_rows() -> list[dict[str, Any]]:
    """Every local profile this backend can probe, default first."""
    server_home = _server_home()
    try:
        server_home = server_home.resolve()
    except OSError:
        pass
    rows: list[dict[str, Any]] = []
    try:
        from hermes_cli.profiles import list_profiles

        for info in list_profiles():
            try:
                path = Path(info.path).resolve()
            except OSError:
                continue
            rows.append({
                "name": str(info.name),
                "path": str(path),
                "is_default": bool(getattr(info, "is_default", False)),
                "is_server": path == server_home,
                "gateway_running": bool(getattr(info, "gateway_running", False)),
                # The server's own row is always enabled: it is serving this request.
                "plugin_enabled": path == server_home or _plugin_enabled_in(path),
            })
    except Exception:  # noqa: BLE001 - never fail the page because profile listing broke
        log.debug("profile enumeration failed", exc_info=True)
    if not rows:
        rows = [{"name": "default", "path": str(server_home), "is_default": True,
                 "is_server": True, "gateway_running": False, "plugin_enabled": True}]
    rows.sort(key=lambda row: (not row["is_default"], row["name"].lower()))
    return rows


def _resolve_profile(name: Optional[str]) -> tuple[Optional[Path], Optional[str], Optional[str], int]:
    """``(home, resolved_name, error, status)`` — ``status`` is the HTTP code for ``error``."""
    wanted = str(name or "").strip()
    rows = _profile_rows()
    if not wanted:
        for row in rows:
            if row["is_server"]:
                return Path(row["path"]), row["name"], None, 200
        return None, None, None, 200
    for row in rows:
        if row["name"] == wanted:
            if not row["plugin_enabled"]:
                # Never bind another profile's credentials without its own opt-in.
                return None, None, f"Quota Watch is not enabled for profile {wanted!r}.", 403
            return Path(row["path"]), row["name"], None, 200
    known = ", ".join(row["name"] for row in rows)
    return None, None, f"Unknown profile {wanted!r} on this machine (known: {known})", 404


# --------------------------------------------------------------------------
# Provider catalog
# --------------------------------------------------------------------------


def _provider_labels() -> dict[str, str]:
    try:
        from hermes_cli.models_catalog_static import _PROVIDER_LABELS  # type: ignore

        labels = {str(k): str(v) for k, v in dict(_PROVIDER_LABELS).items()}
        return labels or dict(_FALLBACK_LABELS)
    except Exception:  # noqa: BLE001
        log.debug("provider catalog unavailable, using fallback labels", exc_info=True)
        return dict(_FALLBACK_LABELS)


def _normalize_provider(raw: str) -> str:
    value = str(raw or "").strip().lower()
    if not value:
        return "unattributed"
    if value.startswith("custom:"):
        return "custom"
    aliases = {"openai": "openai-api", "gemini-code-assist": "gemini", "glm": "zai", "moonshot": "kimi-coding"}
    return aliases.get(value, value)


def _active_providers(days: int = _ACTIVITY_WINDOW_DAYS) -> tuple[set[str], dict[str, float]]:
    """Providers with recorded usage in the window — ``{id: last_seen}`` (no token math)."""
    db_path = Path(str(_hermes_home())) / "state.db"
    if not db_path.is_file():
        return set(), {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)) as conn:
            rows = conn.execute(
                "SELECT billing_provider, MAX(last_seen) FROM session_model_usage "
                "WHERE last_seen >= ? GROUP BY billing_provider",
                (cutoff,),
            ).fetchall()
    except Exception:  # noqa: BLE001 - a locked/absent DB must not 500 the pane
        log.debug("activity read failed", exc_info=True)
        return set(), {}
    last_seen: dict[str, float] = {}
    for billing_provider, seen in rows:
        pid = _normalize_provider(billing_provider)
        if pid == "unattributed":
            continue
        last_seen[pid] = max(last_seen.get(pid, 0.0), float(seen or 0.0))
    return set(last_seen), last_seen


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home())


# --------------------------------------------------------------------------
# Live quota probes
# --------------------------------------------------------------------------


def _window(label: str, used: Optional[float], reset_at: Any = None, detail: Optional[str] = None) -> dict[str, Any]:
    used_value = None if used is None else max(0.0, min(100.0, float(used)))
    return {
        "label": label,
        "used_percent": used_value,
        "remaining_percent": None if used_value is None else max(0.0, min(100.0, 100.0 - used_value)),
        "reset_at": reset_at if isinstance(reset_at, str) else _iso(reset_at),
        "detail": detail,
    }


def _iso(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return None


def _unavailable(reason: str, *, source: str = "") -> dict[str, Any]:
    return {"available": False, "source": source, "title": "Account limits", "plan": None,
            "windows": [], "details": [], "unavailable_reason": reason, "fetched_at": None}


def _describe_error(exc: BaseException) -> str:
    """Wire-safe cause of a failed probe: the class name, plus the status code for an HTTP error.

    Exception text is free text a transport or plugin chose and may carry an opaque token, so it
    never goes on the wire. The details are logged here at debug level instead.
    """
    log.debug("quota probe failed: %s", type(exc).__name__, exc_info=exc)
    name = type(exc).__name__
    if isinstance(exc, (_ProbeAuthError, _ProbeUnsupported)):
        return str(exc)  # built by this module from a status code / fixed text, never from a transport
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{name}: HTTP {exc.response.status_code}"
    return name


class _ProbeAuthError(Exception):
    """Credential missing/rejected — reported as an auth reason, never a stack trace."""


class _ProbeUnsupported(Exception):
    """Endpoint exists in the wild but not for this account — report plainly."""


def _runtime_key(provider: str) -> Optional[str]:
    try:
        from hermes_cli.runtime_provider import resolve_runtime_provider

        runtime = resolve_runtime_provider(requested=provider) or {}
        key = str(runtime.get("api_key") or "").strip()
        return key or None
    except Exception:  # noqa: BLE001 - missing creds are a normal state, not an error
        log.debug("runtime key resolution failed for %s", provider, exc_info=True)
        return None


def _get_json(url: str, headers: dict[str, str]) -> dict[str, Any]:
    with httpx.Client(timeout=_PROBE_TIMEOUT) as client:
        response = client.get(url, headers=headers)
        if response.status_code in (401, 403):
            raise _ProbeAuthError(f"HTTP {response.status_code} — credential rejected or expired")
        response.raise_for_status()
        body = response.text
        if body.strip() == "Not Found":
            raise _ProbeUnsupported("endpoint not offered for this account tier")
        return response.json() or {}


def _serialize_snapshot(snapshot: Any) -> dict[str, Any]:
    windows = []
    for window in getattr(snapshot, "windows", ()) or ():
        used = getattr(window, "used_percent", None)
        windows.append({
            "label": str(getattr(window, "label", "") or "Window"),
            "used_percent": None if used is None else max(0.0, min(100.0, float(used))),
            "remaining_percent": None if used is None else max(0.0, min(100.0, 100.0 - float(used))),
            "reset_at": _iso(getattr(window, "reset_at", None)),
            "detail": getattr(window, "detail", None),
        })
    return {
        "available": bool(getattr(snapshot, "available", False)),
        "source": str(getattr(snapshot, "source", "") or ""),
        "title": str(getattr(snapshot, "title", "") or "Account limits"),
        "plan": getattr(snapshot, "plan", None),
        "windows": windows,
        "details": [str(d) for d in (getattr(snapshot, "details", ()) or ())],
        "unavailable_reason": getattr(snapshot, "unavailable_reason", None),
        "fetched_at": _iso(getattr(snapshot, "fetched_at", None)),
    }


def _probe_standard(provider: str) -> dict[str, Any]:
    from agent.account_usage import fetch_account_usage

    snapshot = fetch_account_usage(provider)
    if snapshot is None:
        return _unavailable("No credentials for this provider in this profile.", source="usage_api")
    return _serialize_snapshot(snapshot)


def _probe_nous() -> dict[str, Any]:
    from agent.account_usage import build_nous_credits_snapshot

    def _fetch():
        from hermes_cli.nous_account import get_nous_portal_account_info

        return get_nous_portal_account_info(force_fresh=True)

    with ThreadPoolExecutor(max_workers=1) as pool:
        info = pool.submit(contextvars.copy_context().run, _fetch).result(timeout=_PROBE_TIMEOUT)
    snapshot = build_nous_credits_snapshot(info)
    if snapshot is None:
        return _unavailable("Not signed in to Nous Portal, or the portal returned no subscription data.",
                            source="portal-account")
    return _serialize_snapshot(snapshot)


def _probe_copilot() -> dict[str, Any]:
    from hermes_cli.copilot_auth import resolve_copilot_token

    try:
        token, _ = resolve_copilot_token()
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"No GitHub Copilot token available ({type(exc).__name__}).")
    if not token:
        return _unavailable("No GitHub Copilot token available. Run `hermes auth` to sign in.")
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/json",
        "Editor-Version": "vscode/1.96.2",
        "Editor-Plugin-Version": "copilot-chat/0.23.0",
        "User-Agent": "GitHubCopilotChat/0.23.0",
    }
    try:
        with httpx.Client(timeout=_PROBE_TIMEOUT) as client:
            response = client.get("https://api.github.com/copilot_internal/user", headers=headers)
            if response.status_code in (401, 403):
                return _unavailable("GitHub rejected the Copilot token (HTTP %d) — re-run `hermes auth`."
                                    % response.status_code, source="copilot_internal")
            if response.status_code >= 400:
                return _unavailable(f"Copilot quota endpoint returned HTTP {response.status_code}.",
                                    source="copilot_internal")
            payload = response.json() or {}
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"Copilot quota probe failed: {_describe_error(exc)}", source="copilot_internal")

    snapshots = payload.get("quota_snapshots") or {}
    reset_at = payload.get("quota_reset_date") or payload.get("limited_user_reset_date")
    windows: list[dict[str, Any]] = []
    details: list[str] = []
    for key, label in (("premium_interactions", "Premium requests"), ("chat", "Chat"), ("completions", "Completions")):
        entry = snapshots.get(key) or {}
        percent_remaining = entry.get("percent_remaining")
        entitlement, remaining = entry.get("entitlement"), entry.get("remaining")
        if entry.get("unlimited"):
            windows.append({"label": label, "used_percent": None, "remaining_percent": 100.0,
                            "reset_at": reset_at, "detail": "unlimited"})
            continue
        if isinstance(entitlement, (int, float)) and entitlement <= 0:
            details.append(f"{label}: not included in this plan")
            continue
        if percent_remaining is None:
            continue
        detail = (f"{remaining:g} of {entitlement:g} left"
                  if isinstance(entitlement, (int, float)) and isinstance(remaining, (int, float)) else None)
        windows.append(_window(label, 100.0 - float(percent_remaining), reset_at, detail))
    plan = payload.get("copilot_plan") or payload.get("access_type_sku")
    if isinstance(plan, str) and plan:
        details.append(f"Plan: {plan}")
    overage = (snapshots.get("premium_interactions") or {}).get("overage_count")
    if isinstance(overage, (int, float)) and overage > 0:
        details.append(f"Overage requests used: {overage:g}")
    if not windows and not details:
        return _unavailable("Copilot returned no quota windows for this account.", source="copilot_internal")
    return {"available": True, "source": "copilot_internal", "title": "GitHub Copilot limits",
            "plan": plan if isinstance(plan, str) else None, "windows": windows, "details": details,
            "unavailable_reason": None, "fetched_at": datetime.now(timezone.utc).isoformat()}


def _probe_opencode_go() -> dict[str, Any]:
    key = _runtime_key("opencode-go")
    if not key:
        return _unavailable("No OpenCode Go API key (OPENCODE_GO_API_KEY) in this profile.", source="zen_go_usage")
    try:
        payload = _get_json("https://opencode.ai/zen/go/v1/usage",
                            {"Authorization": f"Bearer {key}", "Accept": "application/json"})
    except _ProbeAuthError as exc:  # noqa: BLE001
        return _unavailable(f"OpenCode Go rejected the API key ({_describe_error(exc)}).", source="zen_go_usage")
    except _ProbeUnsupported as exc:  # noqa: BLE001
        return _unavailable(f"OpenCode Go quota not available for this account ({_describe_error(exc)}).", source="zen_go_usage")
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"OpenCode Go quota probe failed: {_describe_error(exc)}", source="zen_go_usage")
    usage = payload.get("usage") or {}
    windows = []
    for field, label in (("rolling", "Rolling (5h)"), ("weekly", "Weekly"), ("monthly", "Monthly")):
        entry = usage.get(field) or {}
        percent = entry.get("percent")
        if percent is None:
            continue
        status = entry.get("status")
        windows.append(_window(label, float(percent), entry.get("resetsAt"),
                               None if status in (None, "ok") else f"status: {status}"))
    if not windows:
        return _unavailable("OpenCode Go returned no usage windows.", source="zen_go_usage")
    return {"available": True, "source": "zen_go_usage", "title": "OpenCode Go limits", "plan": "Go",
            "windows": windows, "details": [], "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def _probe_opencode_zen() -> dict[str, Any]:
    key = _runtime_key("opencode-zen")
    if not key:
        return _unavailable("No OpenCode Zen API key (OPENCODE_ZEN_API_KEY) in this profile.", source="zen_credits")
    for url in ("https://api.opencode.ai/v1/credits", "https://opencode.ai/zen/v1/credits"):
        try:
            payload = _get_json(url, {"Authorization": f"Bearer {key}", "Accept": "application/json"})
        except _ProbeUnsupported:
            continue
        except _ProbeAuthError as exc:  # noqa: BLE001
            return _unavailable(f"OpenCode Zen rejected the API key ({_describe_error(exc)}).", source="zen_credits")
        except Exception:  # noqa: BLE001
            continue
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        total, used, remaining = data.get("total_credits"), data.get("used_credits"), data.get("remaining_credits")
        windows: list[dict[str, Any]] = []
        details: list[str] = []
        if isinstance(total, (int, float)) and isinstance(used, (int, float)) and total > 0:
            windows.append(_window("Credits", float(used) / float(total) * 100.0, None,
                                   f"${float(remaining or 0):,.2f} of ${float(total):,.2f} left"))
        elif isinstance(remaining, (int, float)):
            details.append(f"Credits remaining: ${float(remaining):,.2f}")
        if windows or details:
            return {"available": True, "source": "zen_credits", "title": "OpenCode Zen credits", "plan": None,
                    "windows": windows, "details": details, "unavailable_reason": None,
                    "fetched_at": datetime.now(timezone.utc).isoformat()}
    return _unavailable("OpenCode Zen exposes no reachable credits/usage endpoint for this key — "
                        "it is pay-as-you-go.", source="zen_credits")


def _probe_zai() -> dict[str, Any]:
    key = _runtime_key("zai")
    if not key:
        return _unavailable("No Z.AI / GLM API key (GLM_API_KEY) in this profile.", source="zai_quota")
    try:
        payload = _get_json("https://api.z.ai/api/monitor/usage/quota/limit",
                            {"Authorization": f"Bearer {key}", "Accept": "application/json"})
    except _ProbeAuthError as exc:  # noqa: BLE001
        return _unavailable(f"Z.AI rejected the API key ({_describe_error(exc)}).", source="zai_quota")
    except _ProbeUnsupported as exc:  # noqa: BLE001
        return _unavailable(f"Z.AI quota not available for this account ({_describe_error(exc)}).", source="zai_quota")
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"Z.AI quota probe failed: {_describe_error(exc)}", source="zai_quota")
    windows: list[dict[str, Any]] = []
    for item in payload.get("limits") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "").upper()
        percent = item.get("percentage")
        total, current, usage_value = item.get("total"), item.get("currentValue"), item.get("usage")
        if percent is None and isinstance(current, (int, float)) and isinstance(total or usage_value, (int, float)):
            base = total or usage_value
            if base:
                percent = float(current) / float(base) * 100.0
        if kind == "TOKENS_LIMIT":
            label = "Session (5h)"
        elif kind == "TIME_LIMIT":
            label = "Tool quota"
        elif item.get("unit") == 6:
            label = "Weekly"
        else:
            label = kind.replace("_", " ").title() or "Limit"
        remaining = item.get("remaining")
        window = _window(label, percent, None, f"{remaining} left" if remaining is not None else None)
        if window["used_percent"] is not None:
            windows.append(window)
    if not windows:
        return _unavailable("Z.AI returned no parseable quota limits.", source="zai_quota")
    return {"available": True, "source": "zai_quota", "title": "Z.AI coding plan limits", "plan": None,
            "windows": windows, "details": [], "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def _probe_kimi() -> dict[str, Any]:
    key = _runtime_key("kimi-coding")
    if not key:
        return _unavailable("No Kimi API key (KIMI_API_KEY) in this profile.", source="kimi_usages")
    try:
        payload = _get_json("https://api.kimi.com/coding/v1/usages",
                            {"Authorization": f"Bearer {key}", "Accept": "application/json"})
    except _ProbeAuthError as exc:  # noqa: BLE001
        return _unavailable(f"Kimi rejected the API key ({_describe_error(exc)}).", source="kimi_usages")
    except _ProbeUnsupported as exc:  # noqa: BLE001
        return _unavailable(f"Kimi coding plan quota not available for this account ({_describe_error(exc)}).", source="kimi_usages")
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"Kimi quota probe failed: {_describe_error(exc)}", source="kimi_usages")

    windows: list[dict[str, Any]] = []
    usage = payload.get("usage") or {}

    def _num(value: Any) -> Optional[float]:
        try:
            return float(str(value))
        except (TypeError, ValueError):
            return None

    used, limit = _num(usage.get("used")), _num(usage.get("limit"))
    if used is not None and limit:
        windows.append(_window("Weekly", used / limit * 100.0, usage.get("resetTime"),
                               f"{max(0.0, limit - used):g} of {limit:g} left"))
    for entry in payload.get("limits") or []:
        if isinstance(entry, dict) and entry.get("percentage") is not None:
            windows.append(_window(str(entry.get("window") or entry.get("name") or "Limit"),
                                   float(entry["percentage"]),
                                   entry.get("resetTime") or entry.get("reset_time")))
    if not windows:
        return _unavailable("Kimi returned no parseable usage windows.", source="kimi_usages")
    return {"available": True, "source": "kimi_usages", "title": "Kimi coding plan limits", "plan": None,
            "windows": windows, "details": [], "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def _probe_minimax() -> dict[str, Any]:
    key = _runtime_key("minimax")
    if not key:
        return _unavailable("No MiniMax API key (MINIMAX_API_KEY) in this profile.", source="minimax_remains")
    payload = None
    last_error: Optional[str] = None
    for url in ("https://api.minimax.io/v1/api/openplatform/coding_plan/remains",
                "https://www.minimax.io/v1/api/openplatform/coding_plan/remains"):
        try:
            payload = _get_json(url, {"Authorization": f"Bearer {key}", "Accept": "application/json"})
            break
        except _ProbeAuthError as exc:  # noqa: BLE001
            return _unavailable(f"MiniMax rejected the API key ({_describe_error(exc)}).", source="minimax_remains")
        except _ProbeUnsupported as exc:  # noqa: BLE001
            return _unavailable(f"MiniMax coding plan quota not available for this account ({_describe_error(exc)}).",
                                source="minimax_remains")
        except Exception as exc:  # noqa: BLE001
            last_error = _describe_error(exc)
    if payload is None:
        return _unavailable(f"MiniMax quota probe failed: {last_error}", source="minimax_remains")

    windows: list[dict[str, Any]] = []
    for row in payload.get("model_remains") or []:
        if not isinstance(row, dict):
            continue
        model_name = str(row.get("model_name") or "Model")
        for total_key, remaining_key, label in (("current_interval_total_count", "current_interval_usage_count", "5h"),
                                                ("current_weekly_total_count", "current_weekly_usage_count", "weekly")):
            total, remaining = row.get(total_key), row.get(remaining_key)
            if isinstance(total, (int, float)) and total > 0 and isinstance(remaining, (int, float)):
                left = min(max(remaining, 0), total)
                windows.append(_window(f"{model_name} · {label}", (total - left) / total * 100.0, None,
                                       f"{left:g} of {total:g} left"))
    if not windows:
        return _unavailable("MiniMax returned no parseable coding-plan rows.", source="minimax_remains")
    return {"available": True, "source": "minimax_remains", "title": "MiniMax coding plan limits", "plan": None,
            "windows": windows, "details": [], "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def _probe_deepseek() -> dict[str, Any]:
    key = _runtime_key("deepseek")
    if not key:
        return _unavailable("No DeepSeek API key (DEEPSEEK_API_KEY) in this profile.", source="deepseek_balance")
    try:
        payload = _get_json("https://api.deepseek.com/user/balance",
                            {"Authorization": f"Bearer {key}", "Accept": "application/json"})
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"DeepSeek balance probe failed: {_describe_error(exc)}", source="deepseek_balance")
    details = [f"{info.get('currency') or ''} {info.get('total_balance')} balance".strip()
               for info in payload.get("balance_infos") or []
               if isinstance(info, dict) and info.get("total_balance") is not None]
    if not details:
        return _unavailable("DeepSeek returned no balance rows.", source="deepseek_balance")
    return {"available": True, "source": "deepseek_balance", "title": "DeepSeek balance", "plan": None,
            "windows": [], "details": details, "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


_MISTRAL_BILLING_BASE = "https://api.mistral.ai/v1"
# Vibe's own usage gauge reads the same two endpoints (vibe/app_server/_billing.py).
_MISTRAL_PLAN_TITLES = {"FREE": "Free", "INDIVIDUAL": "Pro", "EDU": "Student", "TEAM": "Team"}
# budget_key -> (window label, provider title)
_MISTRAL_BUDGETS = {
    "vibe-cli": ("vibe_budget", "Vibe Code (monthly)"),
    "mistral": ("api_budget", "API budget (monthly)"),
}


def _secret_key(env_name: str) -> Optional[str]:
    """A profile-scoped secret by name (never serialized, never logged)."""
    try:
        from agent.secret_scope import get_secret

        value = get_secret(env_name)
        return value.strip() if isinstance(value, str) and value.strip() else None
    except Exception:  # noqa: BLE001 - unscoped/unavailable means no key
        log.debug("secret lookup failed for %s", env_name, exc_info=True)
        return None


def _mistral_key(provider: str) -> Optional[str]:
    """The provider's key: runtime resolution first, then the plugin's own env var.

    ``vibe-cli`` is served by the vibe-cli model-provider plugin and keeps its key in
    ``MISTRAL_VIBE_API_KEY``; the plain ``mistral`` API profile resolves from its
    credential pool. Both belong to the same Mistral organization, but they are two
    separate subscriptions, so each gets its own card.
    """
    # The plugin's own env var is authoritative for ``vibe-cli``: its runtime profile
    # hands back a placeholder ("vibe-cli"), not the billing key, and a wrong key is a
    # 401 on a card that should have worked. The plain ``mistral`` profile resolves from
    # its credential pool, then falls back to the env var.
    if provider == "vibe-cli":
        return _secret_key("MISTRAL_VIBE_API_KEY") or _runtime_key(provider)
    key = _runtime_key(provider)
    return key or _secret_key("MISTRAL_API_KEY")


def _probe_mistral_billing(provider: str) -> dict[str, Any]:
    """Mistral usage for one provider: the monthly budget row that belongs to it.

    ``GET /billing/budget`` carries both rows of the same plan — ``vibe_budget`` and
    ``api_budget`` — and ``GET /billing/subscription`` only names the plan. Each
    provider reads **only its own row**: the two budgets are never summed, and a missing
    row must not be filled from the other one.
    """
    budget_key, window_label = _MISTRAL_BUDGETS[provider]
    source = f"mistral_billing_{budget_key}"
    key = _mistral_key(provider)
    if not key:
        env = "MISTRAL_VIBE_API_KEY" if provider == "vibe-cli" else "MISTRAL_API_KEY"
        return _unavailable(f"No Mistral key ({env}) in this profile.", source=source)
    auth = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    try:
        budget = _get_json(_MISTRAL_BILLING_BASE + "/billing/budget", auth)
    except _ProbeAuthError as exc:  # noqa: BLE001
        return _unavailable(f"Mistral rejected the key ({_describe_error(exc)}).", source=source)
    except _ProbeUnsupported as exc:  # noqa: BLE001
        return _unavailable(f"Mistral billing is not offered for this account ({_describe_error(exc)}).",
                            source=source)
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"Mistral billing probe failed: {_describe_error(exc)}", source=source)

    block = budget.get(budget_key) if isinstance(budget, dict) else None
    if not isinstance(block, dict):
        return _unavailable(f"Mistral returned no {budget_key} row for this account.", source=source)
    # Only this row's number. The payload also carries a budget-level ``usage_percentage``
    # (the merged figure of whichever budget is active), and reading it here would let the
    # other budget's number land on this card.
    percent = block.get("usage_percentage")
    if not isinstance(percent, (int, float)) or isinstance(percent, bool):
        return _unavailable(f"Mistral returned no usage percentage for the {budget_key} row.",
                            source=source)

    plan = None
    try:
        subscription = _get_json(_MISTRAL_BILLING_BASE + "/billing/subscription", auth)
        name = subscription.get("plan_name")
        if isinstance(name, str) and name.strip():
            plan = _MISTRAL_PLAN_TITLES.get(name.strip().upper(), name.strip())
    except Exception:  # noqa: BLE001 - the plan line is cosmetic; the window still stands
        log.debug("mistral subscription read failed", exc_info=True)

    raw = float(percent)
    details = []
    currency = block.get("currency")
    total = block.get("initial_budget")
    if isinstance(currency, str) and currency.isalpha() and isinstance(total, (int, float)):
        details.append(f"Spent: {raw * float(total) / 100:.2f} of {float(total):.2f} {currency}")
    # The bar stops at 100%, but the number must not: a budget past its limit is a real
    # state, and clamping it silently would hide the overage from the user.
    if raw > 100.0:
        line = f"Over budget: {raw:.1f}% of the monthly allowance used"
        if isinstance(currency, str) and currency.isalpha() and isinstance(total, (int, float)) and float(total) > 0:
            line += f" ({raw * float(total) / 100:.2f} of {float(total):.2f} {currency})"
        details.append(line)
    # Whether usage stops at 100% is a billing setting, not something this probe can
    # claim: the budget row only says whether pay-as-you-go is enabled.
    payg = block.get("payg_enabled")
    if payg is True:
        details.append("Pay-as-you-go: on (usage past 100% is billed)")
    elif payg is False:
        details.append("Pay-as-you-go: off (no billing past 100%)")

    used = max(0.0, min(100.0, raw))
    window_detail = None
    if raw > 100.0:
        # Keep the real figure on the window too, so the row can show it next to the bar.
        window_detail = f"{raw:.1f}% used"
    return {
        "available": True,
        "source": source,
        "title": "Mistral Vibe plan" if provider == "vibe-cli" else "Mistral API plan",
        "plan": plan,
        "windows": [{
            "label": window_label,
            "used_percent": used,
            "remaining_percent": max(0.0, 100.0 - used),
            "reset_at": _iso(_parse_iso(block.get("reset_at"))),
            "detail": window_detail,
        }],
        "details": details,
        "unavailable_reason": None,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


_AGY_PLUGIN_ID = "antigravity-acp-provider"
_AGY_PROBE_TIMEOUT = 10.0
_AGY_ISOLATED_HOME_OPT_OUTS = frozenset({"0", "false", "off", "disabled"})
_AGY_CLI_STEMS = frozenset({"agy", "antigravity"})
_AGY_MODELS_SUFFIX_RE = re.compile(r"\s+models$", re.IGNORECASE)
_AGY_MODELS_PREFIX_RE = re.compile(r"^models\s+within\s+this\s+group:\s*", re.IGNORECASE)
_AGY_WINDOW_ORDER = {"5h": 0, "five_hour": 0, "session": 0, "weekly": 1, "7d": 1}
_AGY_WINDOW_LABELS = {"5h": "5h", "weekly": "Weekly"}
_AGY_CHILD_ENV_KEYS = frozenset({
    "PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "TMP", "TEMP", "TMPDIR",
    "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
})


def _antigravity_launch_config(profile_home: Path) -> dict[str, Any]:
    """Read the profile's ``antigravity-acp-provider/launch_config.json`` safely."""
    path = profile_home / "plugins" / _AGY_PLUGIN_ID / "launch_config.json"
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - unreadable config fails closed
        log.debug("could not read antigravity launch_config.json for %s", profile_home, exc_info=True)
        return {}


def _antigravity_isolated_home(
    profile_home: Path, launch_cfg: Optional[dict[str, Any]] = None,
) -> Optional[Path]:
    """The profile's own isolated Antigravity home — never ambient ``HOME``."""
    cfg = launch_cfg if launch_cfg is not None else _antigravity_launch_config(profile_home)
    env_cfg = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
    explicit = str(env_cfg.get("HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME") or "").strip()
    if explicit:
        if explicit.lower() in _AGY_ISOLATED_HOME_OPT_OUTS:
            return None
        candidate = Path(os.path.expandvars(os.path.expanduser(explicit)))
        return candidate if candidate.is_absolute() and candidate.is_dir() else None
    default = profile_home / "plugin-data" / "antigravity-acp" / "isolated-home"
    return default if default.is_dir() else None


def _antigravity_is_configured(profile_home: Path) -> bool:
    """Whether ``antigravity-acp`` is enabled and has an account home in ``profile_home``."""
    if not _plugin_enabled_in(profile_home, _AGY_PLUGIN_ID):
        return False
    launch_cfg = _antigravity_launch_config(profile_home)
    if _antigravity_isolated_home(profile_home, launch_cfg) is not None:
        return True
    env_cfg = launch_cfg.get("env") if isinstance(launch_cfg.get("env"), dict) else {}
    accounts = str(env_cfg.get("ACP_MUX_ACCOUNTS") or "").strip()
    return bool(accounts and Path(accounts).is_file())


def _is_agy_executable(path_str: Optional[str]) -> Optional[str]:
    if not path_str:
        return None
    candidate = Path(path_str)
    if candidate.stem.lower() not in _AGY_CLI_STEMS:
        return None
    if candidate.is_file() and os.access(str(candidate), os.X_OK):
        return str(candidate)
    return None


def _resolve_agy_cli(
    profile_home: Path, launch_cfg: Optional[dict[str, Any]] = None,
) -> Optional[str]:
    """Resolve the unified ``agy`` binary that supports ``usage --json``."""
    cfg = launch_cfg if launch_cfg is not None else _antigravity_launch_config(profile_home)
    cmd = str(cfg.get("process_command") or "").strip()
    if cmd:
        return _is_agy_executable(cmd) if Path(cmd).is_absolute() else _is_agy_executable(shutil.which(cmd))
    for candidate in (
        shutil.which("agy"),
        str(profile_home / ".local" / "bin" / "agy"),
        str(profile_home / "home" / ".local" / "bin" / "agy"),
    ):
        found = _is_agy_executable(candidate)
        if found:
            return found
    return None


def _agy_child_env(isolated_home: Path) -> dict[str, str]:
    """Minimal child env pinned to the profile's isolated home with auto-update disabled."""
    env = {
        k: v for k, v in os.environ.items()
        if k in _AGY_CHILD_ENV_KEYS and not k.startswith("ACP_MUX_")
    }
    env["HOME"] = str(isolated_home)
    env["GEMINI_HOME"] = str(isolated_home / ".gemini")
    # Prevent the unified CLI from overwriting its own binary during quota polling.
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def _run_agy_usage(
    cli: str, isolated_home: Path, timeout: float = _AGY_PROBE_TIMEOUT,
) -> subprocess.CompletedProcess:
    """Run ``<agy> usage --json`` in an isolated scratch directory."""
    cwd = tempfile.mkdtemp(prefix="quota-watch-agy-")
    try:
        return subprocess.run(  # noqa: S603 - fixed argv, no shell
            [cli, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_agy_child_env(isolated_home),
            cwd=cwd,
        )
    finally:
        shutil.rmtree(cwd, ignore_errors=True)


def _format_agy_group_label(name: str) -> str:
    shortened = _AGY_MODELS_SUFFIX_RE.sub("", name.strip(), count=1).strip()
    shortened = re.sub(r"\s+and\s+", " & ", shortened, flags=re.IGNORECASE)
    return shortened or name.strip() or "Model"


def _parse_agy_usage_payload(raw_stdout: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse ``agy usage --json`` into Quota Watch windows (5h before Weekly) and model details."""
    try:
        payload = json.loads(raw_stdout)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("invalid json") from exc
    if not isinstance(payload, dict) or str(payload.get("status") or "") != "SUCCESS":
        raise ValueError("unsuccessful status")
    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    if not isinstance(data, dict):
        raise ValueError("missing command.data")
    groups = data.get("groups")
    if not isinstance(groups, list):
        raise ValueError("missing groups")

    windows: list[dict[str, Any]] = []
    details: list[str] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("name") or "").strip()
        group_label = _format_agy_group_label(group_name)
        desc = str(group.get("description") or "").strip()
        if desc:
            models_text = _AGY_MODELS_PREFIX_RE.sub("", desc, count=1).strip()
            if models_text:
                details.append(f"{group_label}: {models_text}")

        raw_buckets = [b for b in (group.get("buckets") or []) if isinstance(b, dict)]
        indexed_buckets = sorted(
            enumerate(raw_buckets),
            key=lambda pair: (
                _AGY_WINDOW_ORDER.get(str(pair[1].get("window") or "").strip().lower(), 99),
                pair[0],
            ),
        )
        for _, bucket in indexed_buckets:
            fraction = bucket.get("remaining_fraction")
            if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
                continue
            rem = float(fraction)
            if not math.isfinite(rem):
                continue
            clamped_rem = max(0.0, min(1.0, rem))
            used = round((1.0 - clamped_rem) * 100.0, 2)
            raw_window = str(bucket.get("window") or "").strip()
            win_label = (
                _AGY_WINDOW_LABELS.get(raw_window.lower())
                or raw_window
                or str(bucket.get("name") or "").strip()
                or str(bucket.get("id") or "").strip()
                or "Limit"
            )
            label = f"{group_label} · {win_label}" if group_name else win_label
            reset_at = _iso(_parse_iso(bucket.get("reset_time")))
            windows.append(_window(label, used, reset_at, None))
    return windows, details


def _probe_antigravity_acp() -> dict[str, Any]:
    """Antigravity ACP quota: Core plugin hook first, then profile-scoped ``agy usage --json``."""
    profile_home = _hermes_home()
    if not _plugin_enabled_in(profile_home, _AGY_PLUGIN_ID):
        return _unavailable("Antigravity ACP plugin is not enabled in this profile.", source="agy_usage")

    try:
        from agent.account_usage import fetch_account_usage

        snapshot = fetch_account_usage("antigravity-acp")
        if snapshot is not None and getattr(snapshot, "available", False):
            return _serialize_snapshot(snapshot)
    except Exception:  # noqa: BLE001 - fall back to direct agy CLI query below
        log.debug("antigravity-acp core usage hook unavailable, falling back to agy CLI", exc_info=True)

    launch_cfg = _antigravity_launch_config(profile_home)
    isolated_home = _antigravity_isolated_home(profile_home, launch_cfg)
    if isolated_home is None:
        return _unavailable("Antigravity ACP has no signed-in isolated home in this profile.", source="agy_usage")

    cli = _resolve_agy_cli(profile_home, launch_cfg)
    if cli is None:
        return _unavailable("Antigravity CLI (agy) not found for this profile.", source="agy_usage")

    try:
        proc = _run_agy_usage(cli, isolated_home)
    except subprocess.TimeoutExpired:
        return _unavailable("Antigravity quota probe timed out.", source="agy_usage")
    except Exception as exc:  # noqa: BLE001 - wire-safe class name only
        return _unavailable(f"Antigravity quota probe failed: {_describe_error(exc)}", source="agy_usage")

    rc = int(getattr(proc, "returncode", -1))
    if rc != 0:
        return _unavailable(
            f"Antigravity CLI exited with status {rc} (not signed in or unreachable).",
            source="agy_usage",
        )

    try:
        windows, details = _parse_agy_usage_payload(str(getattr(proc, "stdout", "") or ""))
    except ValueError:
        return _unavailable("Antigravity CLI returned an unreadable usage payload.", source="agy_usage")

    if not windows:
        return _unavailable("Antigravity CLI returned no quota windows.", source="agy_usage")

    return {
        "available": True,
        "source": "agy_usage",
        "title": "Antigravity ACP limits",
        "plan": None,
        "windows": windows,
        "details": details,
        "unavailable_reason": None,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


_PROBES: dict[str, Callable[[], dict[str, Any]]] = {
    "anthropic": lambda: _probe_standard("anthropic"),
    "openai-codex": lambda: _probe_standard("openai-codex"),
    "openrouter": lambda: _probe_standard("openrouter"),
    "nous": _probe_nous,
    "copilot": _probe_copilot,
    "opencode-go": _probe_opencode_go,
    "opencode-zen": _probe_opencode_zen,
    "zai": _probe_zai,
    "kimi-coding": _probe_kimi,
    "minimax": _probe_minimax,
    "deepseek": _probe_deepseek,
    "claude-subscription-directsdk-experimental": lambda: _probe_standard(
        "claude-subscription-directsdk-experimental"),
    "vibe-cli": lambda: _probe_mistral_billing("vibe-cli"),
    "mistral": lambda: _probe_mistral_billing("mistral"),
    "antigravity-acp": _probe_antigravity_acp,
}


def _configured_providers() -> set[str]:
    """Providers with resolvable credentials in the bound profile — names only."""
    configured: set[str] = set()
    for provider in _provider_labels():
        try:
            from hermes_cli.auth import get_provider_auth_state

            state = get_provider_auth_state(provider)
        except Exception:  # noqa: BLE001
            state = None
        if state:
            configured.add(provider)
            continue
        try:
            from hermes_cli.auth import read_credential_pool

            pool = read_credential_pool(provider)
            entries = pool if isinstance(pool, list) else [
                e for e in ((pool or {}).get(provider) or (pool or {}).get("entries") or []) if isinstance(e, dict)
            ]
            if entries:
                configured.add(provider)
                continue
        except Exception:  # noqa: BLE001
            log.debug("credential pool read failed for %s", provider, exc_info=True)
        env_hint = _ENV_HINTS.get(provider)
        if env_hint:
            try:
                from agent.secret_scope import get_secret

                if get_secret(env_hint):
                    configured.add(provider)
            except Exception:  # noqa: BLE001 — unscoped/unavailable means not configured
                log.debug("secret lookup unavailable for %s", provider)
    try:
        if _antigravity_is_configured(_hermes_home()):
            configured.add("antigravity-acp")
    except Exception:  # noqa: BLE001 - unreadable config must not break other providers
        log.debug("antigravity-acp configuration check failed", exc_info=True)
    return configured


# --------------------------------------------------------------------------
# Payload
# --------------------------------------------------------------------------


def _timezone_name() -> str:
    """The active profile's configured IANA timezone, or ``""`` (server-local).

    Hermes already resolves this one way everywhere — ``HERMES_TIMEZONE`` (ignored on a
    multiplexing gateway, where the env var only holds the default profile's value), then
    ``timezone`` in the profile's ``config.yaml``, then server-local — so reuse
    that resolver rather than teaching the UI a second rule. ``""`` is a real
    answer: it tells the desktop to fall back to the machine's own zone.
    """
    try:
        from hermes_time import get_timezone_name

        return str(get_timezone_name() or "")
    except Exception:  # noqa: BLE001 - an unreadable clock must not fail the page
        log.debug("timezone resolution unavailable", exc_info=True)
    return os.environ.get("HERMES_TIMEZONE", "").strip()


def _build_payload(home: Optional[Path], profile_name: Optional[str]) -> dict[str, Any]:
    started = time.time()
    labels = _provider_labels()
    active, last_seen = _run_in_home(home, _active_providers)
    configured = _run_in_home(home, _configured_providers)

    targets = sorted((active | configured) & _QUOTA_CAPABLE)
    probes: dict[str, dict[str, Any]] = {}
    if targets:
        with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(targets))) as pool:
            futures = {
                pool.submit(_run_in_home, home, _PROBES[pid]): pid
                for pid in targets
            }
            for future in as_completed(futures):
                pid = futures[future]
                try:
                    probes[pid] = future.result()
                except Exception as exc:  # noqa: BLE001 - one probe must never sink the page
                    probes[pid] = _unavailable(f"Probe failed: {_describe_error(exc)}")

    names = sorted(active | configured, key=lambda pid: labels.get(pid, pid).lower())
    providers = []
    for pid in names:
        quota = probes.get(pid) or _unavailable(
            "No public subscription-quota API for this provider." if pid in labels
            else "Provider not in the Hermes catalog.",
            source="none",
        )
        providers.append({
            "id": pid,
            "label": labels.get(pid, pid.replace("-", " ").title()),
            "configured": pid in configured,
            "quota_capable": pid in _QUOTA_CAPABLE,
            "active": pid in active,
            "last_active_at": last_seen.get(pid),
            "quota": quota,
        })

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        # IANA name for the timestamps above; "" = let the desktop use its own zone.
        "timezone": _run_in_home(home, _timezone_name),
        "profile": profile_name,
        "probe_seconds": round(time.time() - started, 2),
        "profiles": _profile_rows(),
        "providers": providers,
    }


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


@router.get("/profiles")
def get_profiles() -> dict[str, Any]:
    return {"profiles": _profile_rows()}


@router.get("/usage")
def get_usage(
    profile: Optional[str] = Query(None, description="Hermes profile name; omit for this server's own"),
    refresh: bool = Query(False),
) -> dict[str, Any]:
    home, resolved, error, status = _resolve_profile(profile)
    if error:
        raise HTTPException(status_code=status, detail=error)
    key = f"profile={resolved or ''}"
    now = time.time()
    with _cache_lock:
        entry = _cache.get(key)
        if entry and not refresh and (now - entry["at"]) < _CACHE_TTL_SECONDS:
            payload = dict(entry["payload"])
            payload["cached"] = True
            payload["cache_age_seconds"] = round(now - entry["at"], 1)
            return payload
        existing = _inflight.get(key)
        if existing is None:
            build = _InflightBuild()
            _inflight[key] = build
            owner = True
        else:
            build = existing
            owner = False

    if not owner:
        build.event.wait(timeout=_PROBE_TIMEOUT + 5.0)
        if build.error is not None:
            raise build.error
        if build.payload is not None:
            return dict(build.payload)
        return _build_payload(home, resolved)

    try:
        started = time.time()
        payload = _build_payload(home, resolved)
        payload["cached"] = False
        payload["cache_age_seconds"] = 0.0
        build.payload = payload
        with _cache_lock:
            current = _cache.get(key)
            # A slower build that began before the stored one must not overwrite its fresher data.
            if current is None or current.get("started", 0.0) <= started:
                _cache[key] = {"at": time.time(), "started": started, "payload": payload}
        return dict(payload)
    except BaseException as exc:
        build.error = exc
        raise
    finally:
        with _cache_lock:
            if _inflight.get(key) is build:
                _inflight.pop(key, None)
        build.event.set()


@router.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "plugin": "quota-watch", "cached_profiles": sorted(_cache)}
