#!/usr/bin/env python3
"""Judge-friendly terminal walkthrough for the Magic Signal Audit Desk (paper-only demo).

Zero external dependencies. Runs, in order:
  1. ES fixture  -> deterministic 6/6 PASS + unarmed paper webhook draft
  2. NQ fixture  -> deterministic 6/6 PASS
  3. Incomplete 4h bar -> fail-closed FAIL
  4. Kill switch -> live order and webhook dispatch blocked
  5. Fireworks narrator (open-weight only) in dry-run -> structured paper rationale
  6. Narrator guardrails -> closed-weight model rejected; tampered snapshot refused

Paper only. Not financial advice. Nothing is sent anywhere.
"""

from __future__ import annotations

import copy
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import fireworks_narrator as fn  # noqa: E402
import magic_signal_scorecard as ms  # noqa: E402

WIDTH = 78


def header(step: str, title: str) -> None:
    print()
    print("=" * WIDTH)
    print(f"{step}  {title}")
    print("=" * WIDTH)


def short(h: str | None) -> str:
    return "none" if not h else f"{h[:16]}..."


def print_card(result: ms.ScorecardResult) -> None:
    print(f"  instrument : {result.instrument}   direction: {result.direction}")
    print(f"  verdict    : {result.verdict}   score: {result.score}/6   fill: {result.fill_model}")
    if result.blocked_reason:
        print(f"  blocked    : {result.blocked_reason}")
    for i, g in enumerate(result.gates, start=1):
        mark = "PASS" if g.passed else "FAIL"
        print(f"   {i}. [{mark}] {g.gate:<16} {g.reason[:90]}")
    print(f"  scorecard_hash (frozen rules): {result.scorecard_hash}")
    print(f"  decision_hash  (this evidence): {result.decision_hash}")


def main() -> int:
    print("#" * WIDTH)
    print("  MAGIC SIGNAL AUDIT DESK - paper-only demo")
    print("  Startup track | open-weight-only models | deterministic 6-point scorecard")
    print("  PAPER ONLY. NOT FINANCIAL ADVICE. NO LIVE ORDERS.")
    print("#" * WIDTH)

    es = ms.load_fixture(str(HERE / "fixtures" / "es_v1.json"))
    nq = ms.load_fixture(str(HERE / "fixtures" / "nq_v1.json"))

    header("STEP 1/6", "ES: six deterministic gates on completed bars")
    es_res = ms.evaluate_fixture(es)
    print_card(es_res)
    wh = ms.build_paper_webhook(es_res)
    print(f"  paper webhook draft: eligible={wh['eligible']} armed={wh['armed']} fire={wh['fire']} "
          f"destination={wh['destination']} order_quantity={wh['order_quantity']}")
    forming = es_res.htf_forming_bar_excluded
    print(f"  forming 4h bar excluded from the regime: {forming}")

    header("STEP 2/6", "NQ: same frozen rules, reproducible hashes")
    nq_res = ms.evaluate_fixture(nq)
    print_card(nq_res)
    again = ms.evaluate_fixture(nq)
    print(f"  re-run decision_hash identical: {again.decision_hash == nq_res.decision_hash}")

    header("STEP 3/6", "Incomplete 4h bar -> fail closed")
    forming_only = [b for b in es["htf_bars"] if not b.get("complete", True)]
    inc = ms.evaluate_scorecard(es["instrument"], forming_only, es["signal_bars"], es["direction"], as_of=es.get("as_of"))
    print_card(inc)
    print(f"  paper webhook draft eligible: {ms.build_paper_webhook(inc)['eligible']}")

    header("STEP 4/6", "Kill switch: live orders and webhook dispatch are blocked")
    ks = ms.default_kill_switch()
    print(f"  kill switch mode: {ks.mode}  paper_only={ks.paper_only}")
    for label, fnc in (("place_live_order()", ms.place_live_order), ("dispatch_webhook()", ms.dispatch_webhook)):
        try:
            fnc()
            print(f"  {label}: NOT BLOCKED (unexpected)")
        except ms.KillSwitchBlocked as exc:
            print(f"  {label}: BLOCKED -> {exc}")
    live = ms.evaluate_fixture(es)  # baseline
    forced = ms.evaluate_scorecard(es["instrument"], es["htf_bars"], es["signal_bars"], es["direction"],
                                   as_of=es.get("as_of"), kill_switch=ms.KillSwitch(mode="live", paper_only=False))
    print(f"  baseline ES verdict: {live.verdict}; with a non-paper kill switch: {forced.verdict} ({forced.blocked_reason})")

    header("STEP 5/6", "Fireworks narrator (open-weight only) explains the verified snapshot")
    key_state = "set" if os.environ.get("FIREWORKS_API_KEY", "").strip() else "unset -> deterministic dry-run"
    print(f"  FIREWORKS_API_KEY: {key_state}")
    print(f"  model category: {fn.MODEL_CATEGORY}")
    print("  open-weight allowlist:")
    for m in fn.OPEN_WEIGHT_ALLOWLIST:
        print(f"    - {m}")
    es_snap = es_res.to_dict()
    out = fn.narrate(es_snap, dry_run=True)
    print(f"  mode: {out['mode']}   model: {out['model']}")
    print(f"  verdict (copied from snapshot): {out['verdict']}   score: {out['score']}/6")
    print(f"  summary: {out['narration']['summary']}")
    for note in out["narration"]["gate_notes"]:
        print(f"    - {note[:100]}")
    print(f"  bound to decision_hash: {short(out['decision_hash'])}")
    fail_out = fn.narrate(inc.to_dict(), dry_run=True)
    print(f"  incomplete-4h narration keeps verdict: {fail_out['verdict']} | {fail_out['narration']['summary']}")

    header("STEP 6/6", "Narrator guardrails")
    closed = fn.narrate(es_snap, dry_run=True, model="closed-weight-provider-model")
    print(f"  closed/unknown model request -> mode: {closed['mode']}; model used: {closed['model']}")
    print(f"    {closed['error'][:110]}")
    auto = fn.narrate(es_snap, dry_run=True, model="auto")
    print(f"  'auto' routing request (may pick closed models) -> mode: {auto['mode']}")
    tampered = copy.deepcopy(inc.to_dict())
    tampered["verdict"] = "PASS"
    ref = fn.narrate(tampered, dry_run=True)
    print(f"  tampered snapshot (FAIL edited to PASS) -> status: {ref['status']}; {ref.get('refusal_reason')}")

    print()
    print("#" * WIDTH)
    print("  END OF DEMO - paper only, not financial advice, no orders placed, nothing sent.")
    print("#" * WIDTH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
