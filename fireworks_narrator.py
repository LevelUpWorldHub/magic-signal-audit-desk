#!/usr/bin/env python3
"""Fireworks AI narration adapter for Magic Signal paper alerts (paper-only).

Zero external dependencies (standard library urllib/json only).

The narrator consumes ONLY a verified deterministic scorecard snapshot produced by
magic_signal_scorecard.py and produces a structured paper-alert rationale. It is
strictly prohibited from:
  * flipping a FAIL gate or FAIL verdict to PASS,
  * emitting live orders, sizing, or arming a webhook,
  * changing any hash, gate stamp, or verdict.

Guardrails:
  * The snapshot's decision_hash is recomputed before any narration; a tampered or
    inconsistent snapshot is refused (fail-closed) and no model is called.
  * verdict / score / gates in the output are ALWAYS copied from the verified
    snapshot, never from model output.
  * Model text is scanned for order/advice language and verdict contradictions; on
    any hit the narration falls back to the deterministic template.
  * OPEN-WEIGHT ONLY: the model (FIREWORKS_MODEL env or argument) must be on OPEN_WEIGHT_ALLOWLIST.
    Closed-weight, "auto", or unknown model IDs are rejected fail-closed before any network call.
  * FIREWORKS_API_KEY is read from the environment only. When unset (or when
    --dry-run / FIREWORKS_DRY_RUN=1), a deterministic dry-run template is used and
    no network call is made. No keys are hardcoded.

Fireworks endpoint: OpenAI-compatible chat completions at
https://api.fireworks.ai/inference/v1/chat/completions
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any, Callable

import magic_signal_scorecard as ms

FIREWORKS_CHAT_URL = "https://api.fireworks.ai/inference/v1/chat/completions"
# Buildathon lock (CEO-relayed executive order, Dec 18, 2026): Startup track, OPEN-WEIGHT ONLY.
MODEL_CATEGORY = "open_weight_only"
OPEN_WEIGHT_ALLOWLIST = (
    "accounts/fireworks/models/llama-v3p3-70b-instruct",
    "accounts/fireworks/models/deepseek-v3",
    "accounts/fireworks/models/qwen2p5-72b-instruct",
    "accounts/fireworks/models/gpt-oss-20b",
    "accounts/fireworks/models/gpt-oss-120b",
)
# The model IDs above resolved on https://fireworks.ai/models/fireworks/<slug> (HTTP 200, Dec 18, 2026).
# Their open-weight status rests on the publishers' open-weight releases; confirm against the event's
# own open-weight list if the organizers publish one.
DEFAULT_MODEL = "accounts/fireworks/models/llama-v3p3-70b-instruct"


class ModelNotAllowed(ValueError):
    pass


def resolve_open_weight_model(requested: str | None = None) -> str:
    """Return an allowlisted open-weight Fireworks model ID, or raise ModelNotAllowed (fail-closed).

    Rejected: closed-weight provider models (Anthropic Claude, OpenAI GPT, Google Gemini, ...),
    Nexus "auto" routing (which may select closed models), and unknown IDs.
    """
    model = (requested if requested is not None else os.environ.get("FIREWORKS_MODEL", "")).strip()
    if not model:
        model = DEFAULT_MODEL
    if model not in OPEN_WEIGHT_ALLOWLIST:
        raise ModelNotAllowed(
            f"model {model!r} is not on the open-weight-only allowlist {list(OPEN_WEIGHT_ALLOWLIST)}"
        )
    return model
NARRATION_SCHEMA = "magic-signal-paper-narration-v1"

SYSTEM_PROMPT = (
    "You write short, factual rationales for PAPER-ONLY research alerts. "
    "You are given a verified deterministic scorecard snapshot. "
    "Never change, dispute, or upgrade any gate result or the verdict. "
    "Never give trading instructions, buy/sell recommendations, position sizes, or price targets. "
    "Never claim profitability. Always state that this is paper only and not financial advice. "
    "Return JSON with keys: summary (string), gate_notes (array of 6 strings, one per gate in order)."
)

FORBIDDEN_PATTERNS = [
    r"\bbuy\b", r"\bsell\b", r"\bgo long\b", r"\bgo short\b", r"\benter (a |the )?(trade|position)\b",
    r"\bplace (an? )?order\b", r"\blive order\b", r"\bmarket order\b", r"\blimit order\b",
    r"\bposition siz", r"\bcontracts?\b.*\bsize", r"\bleverage\b", r"\bguaranteed\b", r"\bprofit",
    r"\bprice target\b", r"\bexecute\b",
]
PASS_CLAIM = re.compile(r"\b(pass(ed|es)?|6/6|all six)\b", re.IGNORECASE)
FAIL_WORD = re.compile(r"\bfail(ed|s|ure)?\b", re.IGNORECASE)


class NarrationRefused(RuntimeError):
    pass


def _dry_run_requested(force_dry_run: bool) -> bool:
    return force_dry_run or os.environ.get("FIREWORKS_DRY_RUN", "").strip() in ("1", "true", "yes")


def deterministic_narration(snapshot: dict[str, Any]) -> dict[str, Any]:
    gates = snapshot["gates"]
    failed = [g["gate"] for g in gates if not g["passed"]]
    if snapshot["verdict"] == "PASS":
        summary = (
            f"{snapshot['instrument']} {snapshot['direction']}: deterministic scorecard PASS 6/6 on completed bars. "
            "Paper-alert draft only; webhook unarmed."
        )
    else:
        summary = (
            f"{snapshot['instrument']} {snapshot['direction']}: deterministic scorecard FAIL "
            f"({snapshot['score']}/6). Failed or closed gates: {', '.join(failed) or 'n/a'}. No paper alert."
        )
    notes = [f"{g['gate']}: {'PASS' if g['passed'] else 'FAIL'} - {g['reason']}" for g in gates]
    return {"summary": summary, "gate_notes": notes}


def _text_violations(text: str, snapshot: dict[str, Any]) -> list[str]:
    hits = [p for p in FORBIDDEN_PATTERNS if re.search(p, text, re.IGNORECASE)]
    if snapshot["verdict"] != "PASS" and PASS_CLAIM.search(text) and not FAIL_WORD.search(text):
        hits.append("claims_pass_on_fail_snapshot")
    any_fail = any(not g["passed"] for g in snapshot["gates"])
    if any_fail and re.search(r"\ball (six )?gates pass", text, re.IGNORECASE):
        hits.append("claims_all_gates_pass_with_failed_gate")
    return hits


def _call_fireworks(snapshot: dict[str, Any], api_key: str, model: str, timeout: float = 20.0) -> dict[str, Any]:
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 600,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps({
                "instrument": snapshot["instrument"],
                "direction": snapshot["direction"],
                "verdict": snapshot["verdict"],
                "score": snapshot["score"],
                "gates": [{"gate": g["gate"], "passed": g["passed"], "reason": g["reason"]} for g in snapshot["gates"]],
                "decision_hash": snapshot["decision_hash"],
            }, sort_keys=True)},
        ],
    }
    req = urllib.request.Request(
        FIREWORKS_CHAT_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https endpoint
        payload = json.loads(resp.read().decode("utf-8"))
    content = payload["choices"][0]["message"]["content"]
    parsed = json.loads(content)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("summary"), str):
        raise ValueError("model output is not the expected JSON object")
    notes = parsed.get("gate_notes")
    if not isinstance(notes, list) or len(notes) != 6 or not all(isinstance(n, str) for n in notes):
        raise ValueError("model output gate_notes malformed")
    return {"summary": parsed["summary"], "gate_notes": notes}


def narrate(
    snapshot: dict[str, Any],
    *,
    dry_run: bool = False,
    model: str | None = None,
    transport: Callable[[dict[str, Any], str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a structured paper-alert rationale bound to a verified snapshot."""
    intact, why = ms.snapshot_is_intact(snapshot)
    base = {
        "schema": NARRATION_SCHEMA,
        "paper_only": True,
        "live_order": False,
        "order_quantity": None,
        "webhook_armed": False,
        "disclaimer": ms.DISCLAIMER,
    }
    if not intact:
        return {
            **base,
            "status": "refused",
            "refusal_reason": f"fail-closed: {why}",
            "mode": "none",
            "verdict": "FAIL",
            "score": None,
            "gates": [],
        }

    fallback = deterministic_narration(snapshot)
    api_key = os.environ.get("FIREWORKS_API_KEY", "").strip()
    mode = "dry_run"
    narration = fallback
    guard_hits: list[str] = []
    error: str | None = None
    try:
        chosen_model: str | None = resolve_open_weight_model(model)
    except ModelNotAllowed as exc:
        chosen_model = None
        error = f"fail-closed: {exc}"
        mode = "rejected_model_not_open_weight"

    if chosen_model is not None and api_key and not _dry_run_requested(dry_run):
        try:
            candidate = (transport or _call_fireworks)(snapshot, api_key, chosen_model)
            text = candidate["summary"] + " " + " ".join(candidate["gate_notes"])
            guard_hits = _text_violations(text, snapshot)
            if guard_hits:
                mode = "fireworks_rejected_fallback_dry_run"
            else:
                narration = candidate
                mode = "fireworks"
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError, OSError) as exc:
            error = f"fireworks call failed: {type(exc).__name__}"
            mode = "fireworks_error_fallback_dry_run"

    # Authoritative fields are copied from the verified snapshot only.
    return {
        **base,
        "status": "ok",
        "mode": mode,
        "instrument": snapshot["instrument"],
        "direction": snapshot["direction"],
        "verdict": snapshot["verdict"],
        "score": snapshot["score"],
        "gates": [{"gate": g["gate"], "passed": g["passed"]} for g in snapshot["gates"]],
        "scorecard_hash": snapshot["scorecard_hash"],
        "decision_hash": snapshot["decision_hash"],
        "evidence_hash": snapshot.get("evidence_hash"),
        "narration": narration,
        "guardrail_hits": guard_hits,
        "error": error,
        "model_category": MODEL_CATEGORY,
        "model": chosen_model,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Narrate a Magic Signal paper scorecard (paper-only)")
    ap.add_argument("fixture", help="scorecard fixture JSON")
    ap.add_argument("--dry-run", action="store_true", help="force deterministic dry-run (no network)")
    ap.add_argument("--model", default=None, help="open-weight Fireworks model ID (allowlisted only)")
    args = ap.parse_args(argv)
    result = ms.evaluate_fixture(ms.load_fixture(args.fixture))
    out = narrate(result.to_dict(), dry_run=args.dry_run, model=args.model)
    print(json.dumps(out, indent=2, sort_keys=True))
    if out["status"] != "ok":
        return 2
    return 3 if out.get("mode") == "rejected_model_not_open_weight" else 0


if __name__ == "__main__":
    sys.exit(main())
