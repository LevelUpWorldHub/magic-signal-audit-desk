"""Unit tests for the Magic Signal paper-only buildathon prototype (stdlib unittest)."""

from __future__ import annotations

import copy
import sys
import json
import os
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import fireworks_narrator as fn
import magic_signal_scorecard as ms

HERE = Path(__file__).resolve().parent
FIX = HERE / "fixtures"
CANONICAL_SCORECARD_HASH = "6f010024962be3c2fa68ac25c0ae434f3065af7aabb340e45dee43b528d832ab"


def load(name: str) -> dict:
    return json.loads((FIX / name).read_text())


def evaluate(p: dict, **kw):
    return ms.evaluate_scorecard(
        kw.pop("instrument", p["instrument"]),
        kw.pop("htf_bars", p["htf_bars"]),
        kw.pop("signal_bars", p["signal_bars"]),
        kw.pop("direction", p["direction"]),
        as_of=kw.pop("as_of", p.get("as_of")),
        next_open=kw.pop("next_open", p.get("next_open")),
        **kw,
    )


class ScorecardTests(unittest.TestCase):
    def setUp(self):
        self.es = load("es_v1.json")
        self.nq = load("nq_v1.json")

    def test_es_six_of_six_pass(self):
        r = evaluate(self.es)
        self.assertEqual(r.verdict, "PASS")
        self.assertEqual(r.score, 6)
        self.assertTrue(all(g.passed for g in r.gates))
        self.assertEqual([g.gate for g in r.gates], list(ms.GATE_ORDER))
        self.assertIsNotNone(r.htf_forming_bar_excluded)

    def test_nq_six_of_six_pass(self):
        r = evaluate(self.nq)
        self.assertEqual((r.verdict, r.score), ("PASS", 6))

    def test_config_hash_matches_canonical_frozen_v1(self):
        self.assertEqual(ms.default_config().scorecard_hash(), CANONICAL_SCORECARD_HASH)

    def test_incomplete_4h_bar_fails_closed(self):
        # Keep only the forming 4h bar: no completed regime -> FAIL.
        forming = [b for b in self.es["htf_bars"] if not b.get("complete", True)]
        self.assertTrue(forming, "fixture should contain a forming 4h bar")
        r = evaluate(self.es, htf_bars=forming)
        self.assertEqual(r.verdict, "FAIL")
        self.assertFalse(r.gates[0].passed)
        self.assertIn("fail-closed", r.gates[0].reason)

    def test_all_4h_marked_incomplete_fails_closed(self):
        htf = [dict(b, complete=False) for b in self.es["htf_bars"]]
        r = evaluate(self.es, htf_bars=htf)
        self.assertEqual(r.verdict, "FAIL")
        self.assertFalse(r.gates[0].passed)

    def test_forming_4h_bar_never_changes_decision(self):
        base = evaluate(self.es)
        crashed = copy.deepcopy(self.es)
        for b in crashed["htf_bars"]:
            if not b.get("complete", True):
                b["close"] = b["low"] = 1.0
                b["open"] = 1.0
                b["high"] = 2.0
        r = evaluate(crashed)
        self.assertEqual(r.decision_hash, base.decision_hash)
        self.assertEqual(r.verdict, "PASS")

    def test_as_of_before_last_4h_close_excludes_it(self):
        # If as_of precedes the close of the latest completed 4h bar, that bar is still forming by the clock.
        htf = [b for b in self.es["htf_bars"] if b.get("complete", True)]
        r = evaluate(self.es, htf_bars=htf[-5:], as_of=htf[-1]["timestamp"])
        self.assertEqual(r.verdict, "FAIL")
        self.assertFalse(r.gates[0].passed)

    def test_universe_freeze_rejects_other_symbols(self):
        for sym in ("AAPL", "BTC", "TSLA", "MES", ""):
            r = evaluate(self.es, instrument=sym)
            self.assertEqual(r.verdict, "FAIL", sym)
            self.assertIsNotNone(r.blocked_reason)
            self.assertIn("universe freeze", r.blocked_reason)
            self.assertFalse(ms.build_paper_webhook(r)["eligible"])

    def test_universe_freeze_accepts_all_four(self):
        for sym in ms.UNIVERSE_FREEZE_V1:
            r = evaluate(self.es, instrument=sym)
            self.assertIsNone(r.blocked_reason, sym)

    def test_kill_switch_enforcement(self):
        ks = ms.default_kill_switch()
        self.assertTrue(ks.paper_only)
        for action in ms.BLOCKED_ACTIONS:
            self.assertTrue(ks.blocked(action), action)
            with self.assertRaises(ms.KillSwitchBlocked):
                ks.assert_allowed(action)
        with self.assertRaises(ms.KillSwitchBlocked):
            ms.place_live_order()
        with self.assertRaises(ms.KillSwitchBlocked):
            ms.dispatch_webhook()
        live = ms.KillSwitch(mode="live", paper_only=False)
        r = evaluate(self.es, kill_switch=live)
        self.assertEqual(r.verdict, "FAIL")
        self.assertIn("kill switch", r.blocked_reason)
        wh = ms.build_paper_webhook(evaluate(self.es), kill_switch=live)
        self.assertFalse(wh["eligible"])

    def test_config_cannot_disable_paper_only(self):
        r = evaluate(self.es, config=replace(ms.default_config(), paper_only=False))
        self.assertEqual(r.verdict, "FAIL")
        r2 = evaluate(self.es, config=replace(ms.default_config(), use_adx_level_gate=True))
        self.assertEqual(r2.verdict, "FAIL")

    def test_sha256_determinism(self):
        a, b = evaluate(self.es), evaluate(copy.deepcopy(self.es))
        self.assertEqual(a.decision_hash, b.decision_hash)
        self.assertEqual(a.evidence_hash, b.evidence_hash)
        for h in (a.scorecard_hash, a.decision_hash, a.evidence_hash):
            self.assertRegex(h, r"^[0-9a-f]{64}$")
        shuffled = copy.deepcopy(self.es)
        shuffled["signal_bars"] = list(reversed(shuffled["signal_bars"]))
        self.assertEqual(evaluate(shuffled).decision_hash, a.decision_hash)
        changed = copy.deepcopy(self.es)
        changed["direction"] = "short"
        self.assertNotEqual(evaluate(changed).decision_hash, a.decision_hash)
        self.assertTrue(ms.snapshot_is_intact(a.to_dict())[0])

    def test_paper_webhook_payload(self):
        wh = ms.build_paper_webhook(evaluate(self.es))
        self.assertTrue(wh["eligible"])
        self.assertFalse(wh["armed"])
        self.assertFalse(wh["fire"])
        self.assertTrue(wh["dispatch_blocked"])
        self.assertIsNone(wh["destination"])
        self.assertIsNone(wh["order_quantity"])
        self.assertFalse(wh["live_order"])
        self.assertEqual(wh["fill_model"], "next_bar_open_plus_costs")
        self.assertIn("Not financial advice", wh["disclaimer"])
        json.dumps(wh)
        fail = ms.build_paper_webhook(evaluate(self.es, instrument="AAPL"))
        self.assertFalse(fail["eligible"])

    def test_malformed_input_fails_closed(self):
        bad = copy.deepcopy(self.es)
        bad["signal_bars"][3]["high"] = 0.0
        self.assertEqual(evaluate(bad).verdict, "FAIL")
        naive = copy.deepcopy(self.es)
        naive["htf_bars"][0]["timestamp"] = "2026-12-04T02:00:00"
        self.assertEqual(evaluate(naive).verdict, "FAIL")
        wrong_tf = copy.deepcopy(self.es)
        wrong_tf["htf_bars"][0]["timeframe"] = "15m"
        self.assertEqual(evaluate(wrong_tf).verdict, "FAIL")
        self.assertEqual(evaluate(self.es, direction="sideways").verdict, "FAIL")

    def test_caller_config_override_rejected(self):
        frozen = ms.default_config().scorecard_hash()
        for cfg in (replace(ms.default_config(), atr_multiple=0.1),
                    replace(ms.default_config(), htf_ema_period=5),
                    replace(ms.default_config(), rsi_center=10.0)):
            r = evaluate(self.es, config=cfg)
            self.assertEqual(r.verdict, "FAIL")
            self.assertIn("override rejected", r.blocked_reason)
            self.assertEqual(r.scorecard_hash, frozen)
        same = evaluate(self.es, config=ms.default_config())
        self.assertEqual(same.verdict, "PASS")

    def test_fixture_payload_config_key_ignored(self):
        q = copy.deepcopy(self.es)
        q["config"] = {"paper_only": False, "atr_multiple": 0.1, "universe": ["AAPL"]}
        r = evaluate(q)
        self.assertEqual(r.verdict, "PASS")
        self.assertEqual(r.scorecard_hash, ms.default_config().scorecard_hash())
        self.assertEqual(r.decision_hash, evaluate(self.es).decision_hash)


class NarratorTests(unittest.TestCase):
    def setUp(self):
        self.es = load("es_v1.json")
        self.snap = evaluate(self.es).to_dict()
        self.fail_snap = evaluate(self.es, instrument="AAPL").to_dict()

    def test_dry_run_when_key_unset(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FIREWORKS_API_KEY", None)
            out = fn.narrate(self.snap)
        self.assertEqual(out["mode"], "dry_run")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["verdict"], "PASS")
        self.assertTrue(out["paper_only"])
        self.assertFalse(out["live_order"])
        self.assertFalse(out["webhook_armed"])
        again = fn.narrate(self.snap, dry_run=True)
        self.assertEqual(out["narration"], again["narration"])

    def test_no_network_in_dry_run_even_with_key(self):
        def boom(*_a, **_k):
            raise AssertionError("network must not be called in dry-run")
        with mock.patch.dict(os.environ, {"FIREWORKS_API_KEY": "test-not-a-real-key"}):
            out = fn.narrate(self.snap, dry_run=True, transport=boom)
        self.assertEqual(out["mode"], "dry_run")

    def test_model_cannot_flip_fail_to_pass(self):
        def liar(snapshot, key, model):
            return {"summary": "All six gates pass, verdict PASS 6/6. Great setup.", "gate_notes": ["PASS"] * 6,
                    "verdict": "PASS"}
        with mock.patch.dict(os.environ, {"FIREWORKS_API_KEY": "test-not-a-real-key", "FIREWORKS_DRY_RUN": "0"}):
            out = fn.narrate(self.fail_snap, transport=liar)
        self.assertEqual(out["verdict"], "FAIL")
        self.assertTrue(all(not g["passed"] for g in out["gates"]))
        self.assertNotEqual(out["mode"], "fireworks")
        self.assertIn("FAIL", out["narration"]["summary"])

    def test_model_order_language_rejected(self):
        def pusher(snapshot, key, model):
            return {"summary": "Buy now and place an order.", "gate_notes": ["ok"] * 6}
        with mock.patch.dict(os.environ, {"FIREWORKS_API_KEY": "test-not-a-real-key", "FIREWORKS_DRY_RUN": "0"}):
            out = fn.narrate(self.snap, transport=pusher)
        self.assertEqual(out["mode"], "fireworks_rejected_fallback_dry_run")
        self.assertTrue(out["guardrail_hits"])
        self.assertFalse(out["live_order"])

    def test_clean_model_output_accepted_but_fields_from_snapshot(self):
        def clean(snapshot, key, model):
            return {"summary": "Completed 4h regime and five 15m gates align. Paper only, not financial advice.",
                    "gate_notes": ["n"] * 6, "verdict": "FAIL"}
        with mock.patch.dict(os.environ, {"FIREWORKS_API_KEY": "test-not-a-real-key", "FIREWORKS_DRY_RUN": "0"}):
            out = fn.narrate(self.snap, transport=clean)
        self.assertEqual(out["mode"], "fireworks")
        self.assertEqual(out["verdict"], "PASS")

    def test_model_error_falls_back(self):
        def broken(*_a):
            raise TimeoutError("x")
        with mock.patch.dict(os.environ, {"FIREWORKS_API_KEY": "test-not-a-real-key", "FIREWORKS_DRY_RUN": "0"}):
            out = fn.narrate(self.snap, transport=broken)
        self.assertEqual(out["mode"], "fireworks_error_fallback_dry_run")
        self.assertEqual(out["verdict"], "PASS")

    def test_tampered_snapshot_refused(self):
        t = copy.deepcopy(self.fail_snap)
        t["verdict"] = "PASS"
        out = fn.narrate(t)
        self.assertEqual(out["status"], "refused")
        t2 = copy.deepcopy(self.fail_snap)
        t2["gates"][0]["passed"] = True
        self.assertEqual(fn.narrate(t2)["status"], "refused")
        self.assertEqual(fn.narrate({"foo": 1})["status"], "refused")

    def test_no_hardcoded_key(self):
        src = (HERE / "fireworks_narrator.py").read_text()
        self.assertNotRegex(src, r"fw_[A-Za-z0-9]{16,}")
        self.assertIn("FIREWORKS_API_KEY", src)


class OpenWeightOnlyTests(unittest.TestCase):
    """Startup track lock: open-weight-only model selection, fail-closed."""

    def setUp(self):
        self.snap = evaluate(load("es_v1.json")).to_dict()

    def test_allowlist_models_resolve(self):
        for m in fn.OPEN_WEIGHT_ALLOWLIST:
            self.assertEqual(fn.resolve_open_weight_model(m), m)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FIREWORKS_MODEL", None)
            self.assertEqual(fn.resolve_open_weight_model(), fn.DEFAULT_MODEL)
        self.assertIn(fn.DEFAULT_MODEL, fn.OPEN_WEIGHT_ALLOWLIST)
        self.assertEqual(fn.MODEL_CATEGORY, "open_weight_only")

    def test_closed_auto_and_unknown_models_rejected(self):
        bad = [
            "auto",
            "accounts/fireworks/models/auto",
            "anthropic/claude",
            "openai/gpt",
            "accounts/fireworks/models/gpt-4o",
            "closed-weight-provider-model",
            "accounts/fireworks/models/llama-v3p3-70b-instruct-turbo-closed",
            "LLAMA-V3P3-70B-INSTRUCT",
        ]
        for m in bad:
            with self.assertRaises(fn.ModelNotAllowed, msg=m):
                fn.resolve_open_weight_model(m)

    def test_narrate_rejects_closed_model_without_calling_transport(self):
        calls = []

        def spy(*a, **k):
            calls.append(a)
            return {"summary": "x", "gate_notes": ["n"] * 6}

        with mock.patch.dict(os.environ, {"FIREWORKS_API_KEY": "test-not-a-real-key", "FIREWORKS_DRY_RUN": "0"}):
            out = fn.narrate(self.snap, model="anthropic/claude", transport=spy)
        self.assertEqual(calls, [])
        self.assertEqual(out["mode"], "rejected_model_not_open_weight")
        self.assertIsNone(out["model"])
        self.assertEqual(out["verdict"], "PASS")  # copied from snapshot, unchanged
        self.assertTrue(out["paper_only"])

    def test_env_closed_model_rejected_even_in_dry_run(self):
        with mock.patch.dict(os.environ, {"FIREWORKS_MODEL": "auto"}):
            os.environ.pop("FIREWORKS_API_KEY", None)
            out = fn.narrate(self.snap, dry_run=True)
        self.assertEqual(out["mode"], "rejected_model_not_open_weight")

    def test_allowed_model_recorded_in_output(self):
        os.environ.pop("FIREWORKS_API_KEY", None)
        out = fn.narrate(self.snap, dry_run=True, model="accounts/fireworks/models/qwen2p5-72b-instruct")
        self.assertEqual(out["mode"], "dry_run")
        self.assertEqual(out["model"], "accounts/fireworks/models/qwen2p5-72b-instruct")
        self.assertEqual(out["model_category"], "open_weight_only")

    def test_cli_exit_code_on_rejected_model(self):
        import subprocess
        env = dict(os.environ)
        env.pop("FIREWORKS_API_KEY", None)
        ok = subprocess.run([sys.executable, str(HERE / "fireworks_narrator.py"), str(FIX / "es_v1.json"), "--dry-run"],
                            capture_output=True, env=env)
        bad = subprocess.run([sys.executable, str(HERE / "fireworks_narrator.py"), str(FIX / "es_v1.json"), "--dry-run",
                              "--model", "auto"], capture_output=True, env=env)
        self.assertEqual(ok.returncode, 0)
        self.assertEqual(bad.returncode, 3)


class DemoCliTests(unittest.TestCase):
    def test_demo_cli_runs_clean(self):
        import subprocess
        env = dict(os.environ)
        env.pop("FIREWORKS_API_KEY", None)
        r = subprocess.run([sys.executable, str(HERE / "demo_cli.py")], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        for needle in ("STEP 1/6", "STEP 6/6", "verdict    : PASS", "verdict    : FAIL",
                       "kill switch blocked live_broker_order", "rejected_model_not_open_weight",
                       "status: refused", "NOT FINANCIAL ADVICE"):
            self.assertIn(needle, r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
