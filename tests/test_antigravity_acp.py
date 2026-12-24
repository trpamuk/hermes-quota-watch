"""Antigravity ACP quota probe tests — fake CLI payloads only, no account/network.

Covers:
* Parsing ``agy usage --json`` into 5h-first / weekly-second windows per group.
* Stripping verbose per-bucket text while keeping model rosters in ``details``.
* Enforcing ``AGY_CLI_DISABLE_AUTO_UPDATE=true`` and profile-isolated ``HOME`` / ``GEMINI_HOME``.
* Profile isolation: disabled plugin or missing isolated home spawns zero subprocesses.
* Refusing non-agy executables (e.g. legacy ``antigravity-acp-official``).
* Wire-safe error handling (timeout, non-zero exit code, invalid JSON — never leaking stderr).
* Preferring Hermes Core's ``fetch_account_usage`` snapshot when available.

Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent


def _stub_runtime_deps() -> None:
    if "httpx" not in sys.modules:
        httpx = types.ModuleType("httpx")

        class HTTPStatusError(Exception):
            response = None

        class Client:  # pragma: no cover
            def __init__(self, *args, **kwargs):
                raise AssertionError("network access attempted in a fake-payload test")

        httpx.HTTPStatusError = HTTPStatusError
        httpx.Client = Client
        sys.modules["httpx"] = httpx
    if "fastapi" not in sys.modules:
        fastapi = types.ModuleType("fastapi")

        class APIRouter:
            def get(self, *args, **kwargs):
                return lambda fn: fn

        class HTTPException(Exception):
            def __init__(self, status_code=None, detail=None):
                super().__init__(detail)

        def Query(default=None, **kwargs):
            return default

        fastapi.APIRouter = APIRouter
        fastapi.HTTPException = HTTPException
        fastapi.Query = Query
        sys.modules["fastapi"] = fastapi


def _load_api():
    _stub_runtime_deps()
    spec = importlib.util.spec_from_file_location("qw_plugin_api_agy", REPO / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


API = _load_api()


def _sample_envelope() -> str:
    return json.dumps({
        "conversation_id": "",
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "description": "Shared limits across groups.",
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini Neon, Gemini Carbon",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "description": "You have used some of your weekly limit.",
                                "window": "weekly",
                                "remaining_fraction": 0.4642,
                                "reset_time": "2026-12-24T21:32:51Z",
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "description": "You have used some of your 5-hour limit.",
                                "window": "5h",
                                "remaining_fraction": 0.97,
                                "reset_time": "2026-12-24T22:11:46Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0.91,
                                "reset_time": "2026-12-29T16:50:54Z",
                            },
                            {
                                "id": "3p-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 1,
                            },
                        ],
                    },
                ],
            },
        },
    })


def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class AntigravityAcpProbeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.profile_home = Path(self._tmp.name)
        self.isolated = self.profile_home / "plugin-data" / "antigravity-acp" / "isolated-home"
        self.isolated.mkdir(parents=True)
        self.fake_agy = _make_executable(self.profile_home / "bin" / "agy")
        launch_path = self.profile_home / "plugins" / "antigravity-acp-provider" / "launch_config.json"
        launch_path.parent.mkdir(parents=True)
        launch_path.write_text(json.dumps({
            "process_command": str(self.fake_agy),
            "process_args": ["acp"],
        }), encoding="utf-8")
        # Isolate tests from whatever Hermes Core / provider plugins are installed on the host.
        fake_mod = types.ModuleType("agent.account_usage")
        fake_mod.fetch_account_usage = lambda provider: None
        fake_agent = types.ModuleType("agent")
        fake_agent.account_usage = fake_mod
        self._agent_patch = mock.patch.dict(
            sys.modules, {"agent": fake_agent, "agent.account_usage": fake_mod},
        )
        self._agent_patch.start()

    def tearDown(self):
        self._agent_patch.stop()
        self._tmp.cleanup()

    def test_parse_orders_5h_before_weekly_and_formats_groups(self):
        windows, details = API._parse_agy_usage_payload(_sample_envelope())
        labels = [w["label"] for w in windows]
        self.assertEqual(labels, [
            "Gemini · 5h",
            "Gemini · Weekly",
            "Claude & GPT · 5h",
            "Claude & GPT · Weekly",
        ])
        self.assertAlmostEqual(windows[0]["remaining_percent"], 97.0, places=2)
        self.assertAlmostEqual(windows[1]["remaining_percent"], 46.42, places=2)
        self.assertAlmostEqual(windows[1]["used_percent"], 53.58, places=2)
        self.assertEqual(windows[1]["reset_at"], "2026-12-24T21:32:51+00:00")
        self.assertIsNone(windows[2]["reset_at"])
        self.assertEqual(windows[2]["remaining_percent"], 100.0)
        self.assertTrue(all(w["detail"] is None for w in windows))
        self.assertEqual(details, [
            "Gemini: Gemini Neon, Gemini Carbon",
            "Claude & GPT: Claude Opus 5.5, Claude Sonnet 5.5",
        ])

    def test_child_env_disables_auto_update_and_isolates_home(self):
        with mock.patch.dict(os.environ, {
            "PATH": "/usr/bin",
            "MISTRAL_API_KEY": "secret-should-not-leak",
            "ACP_MUX_PAR": "/some/par",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "false",
        }, clear=True):
            env = API._agy_child_env(self.isolated)
        self.assertEqual(env["HOME"], str(self.isolated))
        self.assertEqual(env["GEMINI_HOME"], str(self.isolated / ".gemini"))
        self.assertEqual(env["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
        self.assertNotIn("MISTRAL_API_KEY", env)
        self.assertNotIn("ACP_MUX_PAR", env)

    def test_disabled_plugin_spawns_zero_subprocesses(self):
        with mock.patch.object(API, "_hermes_home", return_value=self.profile_home), \
             mock.patch.object(API, "_plugin_enabled_in", return_value=False), \
             mock.patch.object(API, "_run_agy_usage", side_effect=AssertionError("must not spawn")):
            out = API._probe_antigravity_acp()
        self.assertFalse(out["available"])
        self.assertIn("not enabled", out["unavailable_reason"])

    def test_missing_isolated_home_spawns_zero_subprocesses(self):
        self.isolated.rmdir()
        with mock.patch.object(API, "_hermes_home", return_value=self.profile_home), \
             mock.patch.object(API, "_plugin_enabled_in", return_value=True), \
             mock.patch.object(API, "_run_agy_usage", side_effect=AssertionError("must not spawn")):
            out = API._probe_antigravity_acp()
        self.assertFalse(out["available"])
        self.assertIn("isolated home", out["unavailable_reason"])

    def test_legacy_official_binary_is_not_invoked_for_usage(self):
        legacy = _make_executable(self.profile_home / "bin" / "antigravity-acp-official")
        launch_path = self.profile_home / "plugins" / "antigravity-acp-provider" / "launch_config.json"
        launch_path.write_text(json.dumps({"process_command": str(legacy)}), encoding="utf-8")
        # Even if an ambient agy binary exists on PATH, an explicit non-agy pin fails closed.
        with mock.patch.object(API.shutil, "which", return_value=str(self.fake_agy)):
            resolved = API._resolve_agy_cli(self.profile_home)
        self.assertIsNone(resolved)

    def test_core_hook_snapshot_wins_without_spawning_cli(self):
        fake_window = types.SimpleNamespace(
            label="Gemini · 5h", used_percent=12.5, reset_at=None, detail=None,
        )
        fake_snap = types.SimpleNamespace(
            available=True,
            source="unified-cli:usage-json",
            title="Account limits",
            plan=None,
            windows=(fake_window,),
            details=(),
            unavailable_reason=None,
            fetched_at=None,
        )
        fake_mod = types.ModuleType("agent.account_usage")
        fake_mod.fetch_account_usage = lambda provider: fake_snap if provider == "antigravity-acp" else None
        fake_agent = types.ModuleType("agent")
        fake_agent.account_usage = fake_mod
        with mock.patch.dict(sys.modules, {"agent": fake_agent, "agent.account_usage": fake_mod}), \
             mock.patch.object(API, "_hermes_home", return_value=self.profile_home), \
             mock.patch.object(API, "_plugin_enabled_in", return_value=True), \
             mock.patch.object(API, "_run_agy_usage", side_effect=AssertionError("must not spawn")):
            out = API._probe_antigravity_acp()
        self.assertTrue(out["available"])
        self.assertEqual(out["source"], "unified-cli:usage-json")
        self.assertEqual(out["windows"][0]["used_percent"], 12.5)
        self.assertEqual(out["windows"][0]["remaining_percent"], 87.5)

    def test_probe_fallback_returns_live_windows(self):
        fake_proc = subprocess.CompletedProcess(
            args=[str(self.fake_agy), "usage", "--json"],
            returncode=0,
            stdout=_sample_envelope(),
            stderr="",
        )
        with mock.patch.object(API, "_hermes_home", return_value=self.profile_home), \
             mock.patch.object(API, "_plugin_enabled_in", return_value=True), \
             mock.patch.object(API, "_run_agy_usage", return_value=fake_proc) as run_mock:
            out = API._probe_antigravity_acp()
        self.assertTrue(out["available"])
        self.assertEqual(out["source"], "agy_usage")
        self.assertEqual(len(out["windows"]), 4)
        self.assertEqual(out["windows"][0]["label"], "Gemini · 5h")
        run_mock.assert_called_once_with(str(self.fake_agy), self.isolated)

    def test_nonzero_exit_never_leaks_stderr(self):
        fake_proc = subprocess.CompletedProcess(
            args=[str(self.fake_agy), "usage", "--json"],
            returncode=1,
            stdout="",
            stderr="Bearer SUPER-SECRET-TOKEN-12345",
        )
        with mock.patch.object(API, "_hermes_home", return_value=self.profile_home), \
             mock.patch.object(API, "_plugin_enabled_in", return_value=True), \
             mock.patch.object(API, "_run_agy_usage", return_value=fake_proc):
            out = API._probe_antigravity_acp()
        self.assertFalse(out["available"])
        self.assertNotIn("SUPER-SECRET-TOKEN", out["unavailable_reason"])
        self.assertIn("status 1", out["unavailable_reason"])

    def test_timeout_returns_wire_safe_unavailable(self):
        with mock.patch.object(API, "_hermes_home", return_value=self.profile_home), \
             mock.patch.object(API, "_plugin_enabled_in", return_value=True), \
             mock.patch.object(API, "_run_agy_usage", side_effect=subprocess.TimeoutExpired("agy", 10.0)):
            out = API._probe_antigravity_acp()
        self.assertFalse(out["available"])
        self.assertIn("timed out", out["unavailable_reason"])

    def test_registered_in_capable_and_probes(self):
        self.assertIn("antigravity-acp", API._QUOTA_CAPABLE)
        self.assertIn("antigravity-acp", API._PROBES)
        self.assertEqual(API._FALLBACK_LABELS.get("antigravity-acp"), "Antigravity ACP")

    def test_concurrent_usage_requests_coalesce_via_singleflight(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        calls = 0
        started = threading.Event()
        release = threading.Event()

        def slow_build(home, profile_name):
            nonlocal calls
            calls += 1
            started.set()
            release.wait(timeout=5.0)
            return {"profile": profile_name, "providers": [], "probe_seconds": 0.1}

        API._cache.clear()
        API._inflight.clear()
        with mock.patch.object(API, "_resolve_profile", return_value=(self.profile_home, "default", None, 200)), \
             mock.patch.object(API, "_build_payload", side_effect=slow_build):
            with ThreadPoolExecutor(max_workers=3) as pool:
                f1 = pool.submit(API.get_usage, "default", True)
                self.assertTrue(started.wait(timeout=2.0))
                f2 = pool.submit(API.get_usage, "default", True)
                f3 = pool.submit(API.get_usage, "default", False)
                # Let f2/f3 attach to the in-flight build before releasing it.
                threading.Event().wait(0.05)
                release.set()
                results = [f1.result(timeout=5.0), f2.result(timeout=5.0), f3.result(timeout=5.0)]
        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r["profile"] == "default" for r in results))
        self.assertEqual(API._inflight, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
