# Magic Signal Audit Desk

**Paper only. Not financial advice. No live orders. No position sizing.**

Startup track entry for the Fireworks Ultra-fast Buildathon (build week Dec 14–20, 2026), open-weight-only model category.
Published by **Level Up World LLC**. Licensed under Apache-2.0 (see `LICENSE`).

Zero external dependencies (Python 3.11+ standard library).

## What it does
- `magic_signal_scorecard.py`: deterministic 6-point scorecard. All six gates must pass; anything missing, incomplete or outside the frozen universe fails closed. Every decision carries a SHA-256 config hash and decision hash. The kill switch is locked to `paper_only`.
- `fireworks_narrator.py`: narration adapter for the Fireworks OpenAI-compatible API. It explains a verified scorecard snapshot and cannot change a verdict. It is restricted to an allowlist of open-weight models; closed-weight, "auto" and unknown model IDs are rejected.
- `demo_cli.py`: terminal walkthrough (ES pass, NQ pass, incomplete 4h bar fail-closed, kill switch, narrator dry run, guardrails).
- `test_scorecard.py`: unit tests.
- `fixtures/`: synthetic ES and NQ inputs.

## Run
    python3 demo_cli.py                                   # full judge walkthrough
    python3 magic_signal_scorecard.py fixtures/es_v1.json --webhook
    python3 fireworks_narrator.py fixtures/es_v1.json --dry-run
    python3 -m unittest discover -s . -v

`fireworks_narrator.py` reads `FIREWORKS_API_KEY` from the environment. If it is unset, or `--dry-run` is passed, it produces a deterministic dry run with no network call. The live narration path has not been exercised; demo output is dry-run.

## Frozen config
The scorecard always scores under the frozen v1 config (scorecard hash `6f010024962be3c2fa68ac25c0ae434f3065af7aabb340e45dee43b528d832ab`). A caller-supplied config that differs from frozen v1 fails closed.

## Prior work, build-week work, and AI assistance

**Prior work (existed before the build week; not claimed as new):**
- The Magic Signal 6-point scorecard rules, the frozen v1 parameters and the paper-only kill-switch design. They are specified in earlier Magic Signal Desk notes (September 2026) and implemented in `LevelUpWorldHub/algorithm-engine` (PR #3, open and not merged as of Dec 18, 2026).
- The synthetic ES and NQ fixtures (`fixtures/es_v1.json`, `fixtures/nq_v1.json`), which are byte-identical copies of the PR #3 fixtures.

**Built during the build week (Dec 14–20, 2026):**
- `magic_signal_scorecard.py`: a zero-dependency standard-library **port** of the frozen v1 rules, written Fri Dec 18, 2026 (about 6:49–6:59 PM PT). It is not the canonical module. Its decision hashes differ from the canonical module only in evidence-text formatting, and it reproduces the canonical config hash.
- `fireworks_narrator.py`: narration adapter with verdict guardrails and open-weight-only enforcement, written Dec 18, 2026.
- `demo_cli.py`: judge walkthrough, written Dec 18, 2026.
- `test_scorecard.py`: unit tests (31 tests), written Dec 18, 2026.
- This README.

**AI assistance:** The build-week code, tests and documentation were written by an AI coding assistant (Magic Signal Desk) at the direction of Level Up World LLC. The prior `algorithm-engine` PR #3 scorecard commit was also AI-assisted (Cursor Agent). Human review is by the entrant.

**Fireworks Nexus:** Use of Fireworks Nexus to build this project is not shown by this repository. Nexus usage evidence is provided separately in the private submission.

## Data
The ES and NQ fixtures are **synthetic** and copied from `algorithm-engine` PR #3. No real market data is included.

## Limitations
- No live data feed, no backtest or walk-forward results, and no performance claims.
- The Fireworks narration path has not been exercised live; demo output is dry-run.
- Research prototype. Paper only. Not financial advice.

## License
Apache License 2.0. Copyright 2026 Level Up World LLC.
