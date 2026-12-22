"""The two Mistral budgets must never leak into each other's card.

One plan, two usage budgets: ``vibe_budget`` (Vibe Code) and ``api_budget`` (API).
``GET /billing/budget`` returns both rows plus a payload-level ``usage_percentage``
that describes whichever budget is "merged"/active. Reading that number on a card
whose own row is missing would paint the other budget's figure on it.

These tests use fake payloads only: no account, no key, no network. They stub
``fastapi``/``httpx`` so they run in CI without installing Hermes' runtime deps.

Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _stub_runtime_deps() -> None:
    """Import-time deps of the backend that CI does not install."""
    if "httpx" not in sys.modules:
        httpx = types.ModuleType("httpx")

        class HTTPStatusError(Exception):
            response = None

        class Client:  # pragma: no cover - never used by these tests
            def __init__(self, *args, **kwargs):
                raise AssertionError("network access attempted in a fake-payload test")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        httpx.HTTPStatusError = HTTPStatusError
        httpx.Client = Client
        sys.modules["httpx"] = httpx
    if "fastapi" not in sys.modules:
        fastapi = types.ModuleType("fastapi")

        class APIRouter:
            def __init__(self, *args, **kwargs):
                pass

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
    spec = importlib.util.spec_from_file_location("qw_plugin_api", REPO / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


API = _load_api()

SUB = {"plan_name": "EDU", "payg_enabled": False}


def _both_rows():
    return {
        "vibe_budget": {"usage_percentage": 20.0, "initial_budget": 150.0, "currency": "USD",
                        "reset_at": "2027-01-01T00:00:00Z", "payg_enabled": False},
        "api_budget": {"usage_percentage": 80.0, "initial_budget": 15.0, "currency": "USD",
                       "reset_at": "2027-01-01T00:00:00Z", "payg_enabled": False},
        "merged": False,
        # The trap: a payload-level figure that a careless probe would read.
        "usage_percentage": 80.0,
    }


class MistralBudgetIsolation(unittest.TestCase):
    def _fake(self, payload):
        def _get(url, headers):
            if url.endswith("/billing/budget"):
                return payload
            if url.endswith("/billing/subscription"):
                return SUB
            raise AssertionError(f"unexpected url {url}")
        return _get

    def setUp(self):
        # Never resolve a real key or leave the process.
        self._real_key = API._mistral_key
        API._mistral_key = lambda provider: "FAKE-KEY"
        self._real_get = API._get_json

    def tearDown(self):
        API._mistral_key = self._real_key
        API._get_json = self._real_get

    def card(self, provider):
        out = API._PROBES[provider]()
        windows = out.get("windows") or []
        return {
            "available": out.get("available"),
            "source": out.get("source"),
            "used": windows[0]["used_percent"] if windows else None,
            "reason": out.get("unavailable_reason"),
        }

    def check(self, payload, expect_vibe, expect_api):
        API._get_json = self._fake(payload)
        vibe, api = self.card("vibe-cli"), self.card("mistral")

        self.assertEqual(vibe["used"], expect_vibe, f"vibe-cli card shows {vibe}")
        self.assertEqual(api["used"], expect_api, f"mistral card shows {api}")
        self.assertEqual(vibe["available"], expect_vibe is not None, f"vibe availability {vibe}")
        self.assertEqual(api["available"], expect_api is not None, f"api availability {api}")
        # Each card names its own row as the source, never the other one's.
        self.assertIn("vibe_budget", vibe["source"])
        self.assertIn("api_budget", api["source"])
        return vibe, api

    def test_each_card_reads_only_its_own_row(self):
        self.check(_both_rows(), 20.0, 80.0)

    def test_missing_vibe_row_does_not_borrow_the_api_number(self):
        payload = _both_rows()
        payload.pop("vibe_budget")          # usage_percentage: 80.0 is still there
        vibe, api = self.check(payload, None, 80.0)
        self.assertIn("vibe_budget", vibe["reason"])

    def test_missing_api_row_does_not_borrow_the_vibe_number(self):
        payload = _both_rows()
        payload.pop("api_budget")
        payload["usage_percentage"] = 20.0  # merged figure now equals the vibe number
        vibe, api = self.check(payload, 20.0, None)
        self.assertIn("api_budget", api["reason"])

    def test_row_without_its_own_percentage_leaves_only_that_card_empty(self):
        payload = {
            "vibe_budget": {"initial_budget": 150.0, "currency": "USD"},
            "api_budget": {"usage_percentage": 80.0, "initial_budget": 15.0, "currency": "USD"},
            "usage_percentage": 80.0,
        }
        self.check(payload, None, 80.0)

    def test_percentage_is_clamped_to_the_wire_range(self):
        payload = _both_rows()
        payload["vibe_budget"]["usage_percentage"] = 137.5
        payload["api_budget"]["usage_percentage"] = -4.0
        API._get_json = self._fake(payload)
        vibe, api = self.card("vibe-cli"), self.card("mistral")
        self.assertEqual(vibe["used"], 100.0)
        self.assertEqual(api["used"], 0.0)

    def test_an_overage_clamps_the_bar_but_still_names_the_real_figure(self):
        """A budget past 100% is a real state: hiding it would be a fabricated bar."""
        payload = _both_rows()
        payload["vibe_budget"]["usage_percentage"] = 137.5
        API._get_json = self._fake(payload)
        out = API._PROBES["vibe-cli"]()
        window = out["windows"][0]
        self.assertEqual(window["used_percent"], 100.0)          # the bar stops at 100
        self.assertEqual(window["remaining_percent"], 0.0)
        self.assertIn("137.5%", window["detail"])                # the number does not
        joined = " | ".join(out["details"])
        self.assertIn("Over budget", joined)
        self.assertIn("137.5%", joined)
        # 137.5% of 150.00 USD = 206.25
        self.assertIn("206.25", joined)
        # The other budget is untouched by its neighbour's overage.
        api = self.card("mistral")
        self.assertEqual(api["used"], 80.0)
        self.assertIsNone(api["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
