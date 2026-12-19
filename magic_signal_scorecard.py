#!/usr/bin/env python3
"""Magic Signal Open - deterministic 6-point auditable scorecard (paper-only prototype).

Zero external dependencies (Python 3.11+ standard library only).

BUILDATHON PROTOTYPE PORT of the frozen v1 rules documented in
LevelUpWorldHub/algorithm-engine (CANONICAL_SCORECARD.md, src/scorecard/; PR #3
head beaf4b40, open and not merged as of 2026-12-18). It is NOT the canonical
module and must not replace it; the canonical home stays algorithm-engine.

Gates (all six must pass; anything missing, incomplete or outside the freeze is FAIL):
  1. htf_ema_regime   completed 4h close vs EMA20 and 3-bar EMA slope; forming 4h bars excluded
  2. ema21_pullback   >=0.5 ATR extension, then EMA21 touch (0.05 ATR pad), then reclaim close, within 12 bars
  3. rsi_macd         RSI14 strictly on the correct side of 50 AND MACD 12/26/9 histogram on the correct side of 0
  4. adx              once-smoothed agreeing DI strictly above opposing DI (ADX>25 is NOT used)
  5. rvol             volume strictly above same America/New_York clock median AND close-location > 0.5
  6. atr_exits        paper stop offset = 1.5*ATR14 + 1 tick slippage; no quantity is ever emitted

Universe freeze v1: ES, NQ, SPY, QQQ. Canonical fill: next-bar open + costs.
Kill switch: paper_only, fail-closed. Not financial advice.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

PROTOTYPE_VERSION = "msd-buildathon-prototype-0.1"
CANONICAL_HOME = "LevelUpWorldHub/algorithm-engine/src/scorecard/"
DISCLAIMER = "Paper only. Not financial advice. No live orders. No position sizing."

TIMEFRAME_DURATION = {"15m": timedelta(minutes=15), "4h": timedelta(hours=4), "1w": timedelta(days=7)}

FILL_MODEL = "next_bar_open_plus_costs"
CONFIG_VERSION = "magic-signal-scorecard-v1"
UNIVERSE_FREEZE_V1 = ("ES", "NQ", "SPY", "QQQ")
GATE_ORDER = ("htf_ema_regime", "ema21_pullback", "rsi_macd", "adx", "rvol", "atr_exits")
BLOCKED_ACTIONS = (
    "live_broker_order",
    "fund_move",
    "unsupervised_sizing",
    "x_post",
    "webhook_arm",
    "external_submit",
)


class InputError(ValueError):
    """Bars the scorecard cannot interpret. Always results in FAIL, never PASS."""


class KillSwitchBlocked(PermissionError):
    def __init__(self, action: str):
        self.action = action
        super().__init__(f"kill switch blocked {action}")


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class ScorecardConfig:
    """Frozen v1 parameters, mirroring algorithm-engine src/scorecard/config.py."""

    version: str = CONFIG_VERSION
    universe: tuple[str, ...] = UNIVERSE_FREEZE_V1
    fill_model: str = FILL_MODEL
    htf_timeframe: str = "4h"
    signal_timeframe: str = "15m"
    weekly_timeframe: str = "1w"
    htf_ema_period: int = 20
    htf_slope_lookback: int = 3
    pullback_ema_period: int = 21
    pullback_lookback_bars: int = 12
    min_extension_atr: float = 0.5
    reclaim_touch_atr: float = 0.05
    rsi_period: int = 14
    rsi_center: float = 50.0
    use_rsi_static_bands: bool = False
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    use_macd_line_sign: bool = False
    use_macd_histogram: bool = True
    adx_period: int = 14
    min_di_ratio: float = 1.0
    use_adx_level_gate: bool = False
    rejected_adx_level: float = 25.0
    rvol_min_ratio: float = 1.0
    rvol_min_samples: int = 3
    rvol_session_tz: str = "America/New_York"
    clv_min: float = 0.5
    atr_period: int = 14
    atr_multiple: float = 1.5
    slippage_ticks: float = 1.0
    commission_per_contract_usd: float = 2.50
    tick_sizes: tuple[tuple[str, float], ...] = (("ES", 0.25), ("NQ", 0.25), ("SPY", 0.01), ("QQQ", 0.01))
    paper_only: bool = True
    require_completed_htf: bool = True

    def hash_payload(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["universe"] = list(self.universe)
        raw["tick_sizes"] = {k: v for k, v in self.tick_sizes}
        return raw

    def scorecard_hash(self) -> str:
        return sha256_canonical(self.hash_payload())

    def rejected_flag_errors(self) -> list[str]:
        errors: list[str] = []
        if self.use_rsi_static_bands:
            errors.append("use_rsi_static_bands is a rejected sub-rule")
        if self.use_macd_line_sign:
            errors.append("use_macd_line_sign is a rejected sub-rule")
        if self.use_adx_level_gate:
            errors.append("use_adx_level_gate is a rejected sub-rule")
        if not self.use_macd_histogram:
            errors.append("use_macd_histogram must stay on")
        if self.paper_only is not True:
            errors.append("paper_only is mandatory")
        if self.fill_model != FILL_MODEL:
            errors.append(f"fill_model must be {FILL_MODEL}")
        if self.require_completed_htf is not True:
            errors.append("require_completed_htf cannot be disabled")
        if tuple(self.universe) != UNIVERSE_FREEZE_V1:
            errors.append("universe must equal the v1 freeze ES/NQ/SPY/QQQ")
        if self.min_di_ratio < 1.0:
            errors.append("min_di_ratio < 1 would pass when the opposing DI leads")
        if self.rvol_min_ratio < 1.0:
            errors.append("rvol_min_ratio < 1 would pass below-typical volume")
        return errors

    def tick_size(self, instrument: str) -> float:
        for name, size in self.tick_sizes:
            if name == instrument:
                if size <= 0:
                    raise ValueError("tick size must be positive")
                return size
        raise KeyError(f"no tick size for {instrument}")


def default_config() -> ScorecardConfig:
    return ScorecardConfig()


# --------------------------------------------------------------------------- kill switch


@dataclass(frozen=True)
class KillSwitch:
    """Paper-only kill switch. paper_only cannot be turned off."""

    enabled: bool = True
    mode: str = "paper_only"
    paper_only: bool = True
    blocks: tuple[str, ...] = BLOCKED_ACTIONS

    def blocked(self, action: str) -> bool:
        if self.mode != "paper_only" or self.paper_only is not True:
            return True  # any non-paper mode blocks everything
        if action in BLOCKED_ACTIONS:
            return True
        return self.enabled and action in self.blocks

    def assert_allowed(self, action: str) -> None:
        if self.blocked(action):
            raise KillSwitchBlocked(action)

    @property
    def intact(self) -> bool:
        return (
            self.mode == "paper_only"
            and self.paper_only is True
            and self.blocked("live_broker_order")
            and self.blocked("unsupervised_sizing")
            and self.blocked("webhook_arm")
        )


def default_kill_switch() -> KillSwitch:
    return KillSwitch()


def place_live_order(*_a: Any, **_k: Any) -> None:
    """There is no live order path. Always raises."""
    raise KillSwitchBlocked("live_broker_order")


def dispatch_webhook(*_a: Any, **_k: Any) -> None:
    """Paper webhook drafts are built, never sent. Always raises."""
    raise KillSwitchBlocked("webhook_arm")


# --------------------------------------------------------------------------- hashing


def canonical_dumps(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def sha256_canonical(payload: Any) -> str:
    return hashlib.sha256(canonical_dumps(payload).encode("utf-8")).hexdigest()


def _detail_from(components: dict[str, Any]) -> str:
    parts = []
    for key in sorted(components):
        value = components[key]
        if isinstance(value, float):
            parts.append(f"{key}=" + ("inf" if math.isinf(value) else f"{value:.8f}"))
        elif isinstance(value, bool):
            parts.append(f"{key}={str(value).lower()}")
        elif value is None:
            parts.append(f"{key}=null")
        else:
            parts.append(f"{key}={value}")
    return ";".join(parts)


# --------------------------------------------------------------------------- bars


def _parse_time(value: Any) -> datetime:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise InputError("bar timestamp must be an ISO-8601 string or datetime")
    if moment.tzinfo is None:
        raise InputError("bar timestamp must be timezone-aware")
    return moment.astimezone(timezone.utc)


def utc_stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Bar:
    timestamp: datetime  # open time
    open: float
    high: float
    low: float
    close: float
    volume: float
    timeframe: str
    complete: bool = True

    @classmethod
    def from_dict(cls, row: dict[str, Any]) -> "Bar":
        try:
            bar = cls(
                timestamp=_parse_time(row["timestamp"]),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row["volume"]),
                timeframe=str(row["timeframe"]),
                complete=bool(row.get("complete", True)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, InputError):
                raise
            raise InputError(f"malformed bar: {exc}") from exc
        if bar.timeframe not in TIMEFRAME_DURATION:
            raise InputError(f"timeframe must be one of {sorted(TIMEFRAME_DURATION)}")
        for v in (bar.open, bar.high, bar.low, bar.close, bar.volume):
            if not math.isfinite(v):
                raise InputError("bar values must be finite")
        if bar.high < max(bar.open, bar.close) or bar.low > min(bar.open, bar.close) or bar.high < bar.low:
            raise InputError("OHLC inconsistent")
        if bar.volume < 0:
            raise InputError("volume must be >= 0")
        return bar

    def close_time(self) -> datetime:
        return self.timestamp + TIMEFRAME_DURATION[self.timeframe]

    def bar_id(self) -> str:
        return f"{self.timeframe}@{utc_stamp(self.timestamp)}"


def _coerce_bars(rows: Any) -> list[Bar]:
    if rows is None:
        return []
    if not isinstance(rows, (list, tuple)):
        raise InputError("bars must be a list")
    return [row if isinstance(row, Bar) else Bar.from_dict(row) for row in rows]


def prepare(bars: list[Bar], timeframe: str, as_of: datetime | None) -> list[Bar]:
    """Sort, reject wrong timeframes/duplicates, drop forming bars.

    Usable only when complete is true and, when as_of is given, close time <= as_of.
    The complete flag never overrides the clock.
    """
    if not bars:
        return []
    for bar in bars:
        if bar.timeframe != timeframe:
            raise InputError(f"expected {timeframe} bars, found {bar.timeframe} at {bar.bar_id()}")
    ordered = sorted(bars, key=lambda b: b.timestamp)
    seen: set[str] = set()
    for bar in ordered:
        if bar.bar_id() in seen:
            raise InputError(f"duplicate bar {bar.bar_id()}")
        seen.add(bar.bar_id())
    return [b for b in ordered if b.complete and not (as_of is not None and b.close_time() > as_of)]


def latest_forming(bars: list[Bar], timeframe: str, as_of: datetime | None) -> Bar | None:
    ordered = sorted((b for b in bars if b.timeframe == timeframe), key=lambda b: b.timestamp)
    if not ordered:
        return None
    last = ordered[-1]
    if (not last.complete) or (as_of is not None and last.close_time() > as_of):
        return last
    return None


# --------------------------------------------------------------------------- indicators


def ema(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    out[period - 1] = sum(values[:period]) / period
    alpha = 2.0 / (period + 1.0)
    for i in range(period, len(values)):
        prev = out[i - 1]
        assert prev is not None
        out[i] = alpha * values[i] + (1.0 - alpha) * prev
    return out


def wilder_smooth(values: list[float | None], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    finite: list[tuple[int, float]] = []
    started = False
    for i, value in enumerate(values):
        if value is None:
            if started:
                raise ValueError("wilder smooth hole")
            continue
        started = True
        finite.append((i, value))
    if len(finite) < period:
        return out
    prev = sum(v for _, v in finite[:period]) / period
    out[finite[period - 1][0]] = prev
    for i, value in finite[period:]:
        prev = prev * (period - 1) / period + value / period
        out[i] = prev
    return out


def true_range(bars: list[Bar]) -> list[float | None]:
    out: list[float | None] = [None] * len(bars)
    for i in range(1, len(bars)):
        out[i] = max(
            bars[i].high - bars[i].low,
            abs(bars[i].high - bars[i - 1].close),
            abs(bars[i].low - bars[i - 1].close),
        )
    return out


def atr_wilder(bars: list[Bar], period: int) -> list[float | None]:
    return wilder_smooth(true_range(bars), period)


def rsi_wilder(closes: list[float], period: int) -> list[float | None]:
    gains: list[float | None] = [None]
    losses: list[float | None] = [None]
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag, al = wilder_smooth(gains, period), wilder_smooth(losses, period)
    out: list[float | None] = [None] * len(closes)
    for i in range(len(closes)):
        g, l = ag[i], al[i]
        if g is None or l is None:
            continue
        if g == 0.0 and l == 0.0:
            out[i] = 50.0
        elif l == 0.0:
            out[i] = 100.0
        else:
            out[i] = 100.0 - 100.0 / (1.0 + g / l)
    return out


def macd_histogram(closes: list[float], fast: int, slow: int, signal: int) -> list[float | None]:
    ef, es = ema(closes, fast), ema(closes, slow)
    line = [None if ef[i] is None or es[i] is None else ef[i] - es[i] for i in range(len(closes))]
    defined = [v for v in line if v is not None]
    sig_def = ema(defined, signal) if defined else []
    sig: list[float | None] = [None] * len(closes)
    k = 0
    for i, v in enumerate(line):
        if v is None:
            continue
        sig[i] = sig_def[k]
        k += 1
    return [None if line[i] is None or sig[i] is None else line[i] - sig[i] for i in range(len(closes))]


def di_pair(bars: list[Bar], period: int) -> tuple[list[float | None], list[float | None]]:
    plus: list[float | None] = [None] * len(bars)
    minus: list[float | None] = [None] * len(bars)
    for i in range(1, len(bars)):
        up = bars[i].high - bars[i - 1].high
        down = bars[i - 1].low - bars[i].low
        plus[i] = up if up > down and up > 0.0 else 0.0
        minus[i] = down if down > up and down > 0.0 else 0.0
    sp, sm, st = wilder_smooth(plus, period), wilder_smooth(minus, period), wilder_smooth(true_range(bars), period)
    pdi: list[float | None] = [None] * len(bars)
    mdi: list[float | None] = [None] * len(bars)
    for i in range(len(bars)):
        if sp[i] is None or sm[i] is None or st[i] is None or st[i] == 0.0:
            continue
        pdi[i] = 100.0 * sp[i] / st[i]
        mdi[i] = 100.0 * sm[i] / st[i]
    return pdi, mdi


def close_location(bar: Bar, up: bool) -> float | None:
    span = bar.high - bar.low
    if span <= 0.0:
        return None
    return (bar.close - bar.low) / span if up else (bar.high - bar.close) / span


def relative_volume_at(bars: list[Bar], index: int, tz_name: str, min_samples: int) -> tuple[float | None, int, str]:
    zone = ZoneInfo(tz_name)
    key = bars[index].timestamp.astimezone(zone).strftime("%H:%M")
    hist = [b.volume for b in bars[:index] if b.timestamp.astimezone(zone).strftime("%H:%M") == key]
    if len(hist) < min_samples:
        return None, len(hist), f"need {min_samples} prior {key} samples, have {len(hist)}"
    median = statistics.median(hist)
    if median <= 0.0:
        return None, len(hist), "baseline median volume is 0"
    return bars[index].volume / median, len(hist), ""


# --------------------------------------------------------------------------- gates


@dataclass(frozen=True)
class GateStamp:
    gate: str
    passed: bool
    bar: str | None
    timestamp: str | None
    value: float | None
    detail: str
    reason: str

    def stamp_dict(self) -> dict[str, Any]:
        v = self.value
        if isinstance(v, float) and math.isinf(v):
            v = None
        return {
            "gate": self.gate,
            "passed": self.passed,
            "bar": self.bar,
            "timestamp": self.timestamp,
            "value": None if v is None else round(v, 8),
            "detail": self.detail,
            "reason": self.reason,
        }


def _stamp(gate: str, passed: bool, reason: str, bar: Bar | None = None, value: float | None = None,
           components: dict[str, Any] | None = None) -> GateStamp:
    return GateStamp(
        gate=gate,
        passed=bool(passed),
        bar=None if bar is None else bar.bar_id(),
        timestamp=None if bar is None else utc_stamp(bar.close_time()),
        value=value,
        detail=_detail_from(components or {}),
        reason=reason,
    )


def gate_htf_regime(htf_bars: list[Bar], side: str, cfg: ScorecardConfig, as_of: datetime | None) -> GateStamp:
    g = "htf_ema_regime"
    usable = prepare(htf_bars, cfg.htf_timeframe, as_of)
    need = cfg.htf_ema_period + cfg.htf_slope_lookback
    forming = latest_forming(htf_bars, "4h", as_of)
    if len(usable) < need:
        extra = f" Latest 4h bar {forming.bar_id()} is incomplete/forming." if forming else ""
        return _stamp(g, False, f"fail-closed: need {need} completed 4h bars for EMA20 + slope, have {len(usable)}; forming bars are excluded.{extra}")
    mem = ema([b.close for b in usable], cfg.htf_ema_period)
    last = usable[-1]
    now, then = mem[-1], mem[-1 - cfg.htf_slope_lookback]
    if now is None or then is None:
        return _stamp(g, False, "fail-closed: EMA undefined on last completed 4h bar", last)
    slope = now - then
    dist = last.close - now
    passed = (dist > 0 and slope > 0) if side == "long" else (dist < 0 and slope < 0)
    note = f" Forming 4h bar {forming.bar_id()} excluded." if forming else ""
    return _stamp(
        g, passed,
        f"{'pass' if passed else 'fail'}: completed 4h {last.bar_id()} close={last.close:.4f}, ema20={now:.4f}, slope={slope:.4f}.{note}",
        last, dist, {"close": last.close, "ema": now, "slope": slope, "forming_excluded": forming is not None},
    )


def gate_pullback(sig: list[Bar], side: str, cfg: ScorecardConfig, as_of: datetime | None) -> GateStamp:
    g = "ema21_pullback"
    usable = prepare(sig, cfg.signal_timeframe, as_of)
    need = max(cfg.pullback_ema_period, cfg.atr_period + 1) + cfg.pullback_lookback_bars
    if len(usable) < need:
        return _stamp(g, False, f"fail-closed: need {need} completed 15m bars, have {len(usable)}")
    mem = ema([b.close for b in usable], cfg.pullback_ema_period)
    width = atr_wilder(usable, cfg.atr_period)
    n = len(usable) - 1
    s = usable[n]
    if mem[n] is None or width[n] is None or width[n] <= 0:
        return _stamp(g, False, "fail-closed: EMA or ATR undefined on signal bar", s)
    long_ = side == "long"
    start = n - cfg.pullback_lookback_bars + 1
    touch = None
    for j in range(n, start - 1, -1):
        if mem[j] is None or width[j] is None or width[j] <= 0:
            continue
        band = cfg.reclaim_touch_atr * width[j]
        if (usable[j].low <= mem[j] + band) if long_ else (usable[j].high >= mem[j] - band):
            touch = j
            break
    ext = None
    if touch is not None:
        for i in range(start, touch):
            if mem[i] is None or width[i] is None or width[i] <= 0:
                continue
            gap = cfg.min_extension_atr * width[i]
            if (usable[i].close >= mem[i] + gap) if long_ else (usable[i].close <= mem[i] - gap):
                ext = i
                break
    reclaimed = (s.close > mem[n]) if long_ else (s.close < mem[n])
    passed = ext is not None and touch is not None and reclaimed
    if passed:
        reason = f"pass: extension at {usable[ext].bar_id()}, touch at {usable[touch].bar_id()}, reclaim close on {s.bar_id()}"
    else:
        miss = []
        if ext is None:
            miss.append("no prior >=0.5 ATR extension")
        if touch is None:
            miss.append("no EMA21 touch in lookback")
        if not reclaimed:
            miss.append("signal close has not reclaimed EMA21")
        reason = "fail: " + "; ".join(miss)
    return _stamp(g, passed, reason, s, s.close - mem[n],
                  {"close": s.close, "ema": mem[n], "atr": width[n], "reclaimed": reclaimed,
                   "extension_index": -1 if ext is None else ext, "touch_index": -1 if touch is None else touch})


def gate_rsi_macd(sig: list[Bar], side: str, cfg: ScorecardConfig, as_of: datetime | None) -> GateStamp:
    g = "rsi_macd"
    usable = prepare(sig, cfg.signal_timeframe, as_of)
    need = cfg.macd_slow + cfg.macd_signal + cfg.rsi_period
    if len(usable) < need:
        return _stamp(g, False, f"fail-closed: need {need} completed 15m bars, have {len(usable)}")
    closes = [b.close for b in usable]
    rsi = rsi_wilder(closes, cfg.rsi_period)[-1]
    hist = macd_histogram(closes, cfg.macd_fast, cfg.macd_slow, cfg.macd_signal)[-1]
    s = usable[-1]
    if rsi is None or hist is None:
        return _stamp(g, False, "fail-closed: RSI or MACD histogram undefined", s)
    if side == "long":
        a, c = rsi > cfg.rsi_center, hist > 0
    else:
        a, c = rsi < cfg.rsi_center, hist < 0
    passed = a and c
    return _stamp(g, passed,
                  f"{'pass' if passed else 'fail'}: RSI={rsi:.4f} side-of-50 ok={a}; MACD histogram={hist:.6f} aligned={c}. 70/30 bands and MACD line sign not used.",
                  s, rsi, {"rsi": rsi, "histogram": hist, "asymmetry": a, "curvature": c})


def gate_adx(sig: list[Bar], side: str, cfg: ScorecardConfig, as_of: datetime | None) -> GateStamp:
    g = "adx"
    usable = prepare(sig, cfg.signal_timeframe, as_of)
    need = 2 * cfg.adx_period + 1
    if len(usable) < need:
        return _stamp(g, False, f"fail-closed: need {need} completed 15m bars, have {len(usable)}")
    pdi, mdi = di_pair(usable, cfg.adx_period)
    s = usable[-1]
    if pdi[-1] is None or mdi[-1] is None:
        return _stamp(g, False, "fail-closed: DI undefined on signal bar", s)
    agreeing, opposing = (pdi[-1], mdi[-1]) if side == "long" else (mdi[-1], pdi[-1])
    ratio = math.inf if opposing == 0 else agreeing / opposing
    if cfg.min_di_ratio <= 1.0:
        passed = agreeing > opposing
    else:
        passed = ratio >= cfg.min_di_ratio and agreeing > opposing
    return _stamp(g, passed,
                  f"{'pass' if passed else 'fail'}: agreeing DI={agreeing:.4f} vs opposing DI={opposing:.4f}. ADX>25 not used.",
                  s, agreeing if math.isinf(ratio) else ratio,
                  {"plus_di": pdi[-1], "minus_di": mdi[-1], "di_ratio": "inf" if math.isinf(ratio) else ratio})


def gate_rvol(sig: list[Bar], side: str, cfg: ScorecardConfig, as_of: datetime | None) -> GateStamp:
    g = "rvol"
    usable = prepare(sig, cfg.signal_timeframe, as_of)
    if len(usable) < 2:
        return _stamp(g, False, "fail-closed: no completed 15m signal bar")
    s = usable[-1]
    ratio, samples, why = relative_volume_at(usable, len(usable) - 1, cfg.rvol_session_tz, cfg.rvol_min_samples)
    clv = close_location(s, side == "long")
    if ratio is None or clv is None:
        return _stamp(g, False, f"fail-closed: {why or 'close location undefined (zero range)'}", s, ratio, {"samples": samples})
    v_ok, l_ok = ratio > cfg.rvol_min_ratio, clv > cfg.clv_min
    passed = v_ok and l_ok
    return _stamp(g, passed,
                  f"{'pass' if passed else 'fail'}: rVol={ratio:.4f} vs median of {samples} same-clock bars; CLV={clv:.4f}.",
                  s, ratio, {"rvol": ratio, "samples": samples, "clv": clv})


def gate_atr(sig: list[Bar], side: str, cfg: ScorecardConfig, instrument: str, as_of: datetime | None,
             next_open: float | None, switch: KillSwitch) -> GateStamp:
    g = "atr_exits"
    if not switch.intact or cfg.paper_only is not True:
        return _stamp(g, False, "fail-closed: kill switch / config is not paper_only")
    usable = prepare(sig, cfg.signal_timeframe, as_of)
    if len(usable) < cfg.atr_period + 1:
        return _stamp(g, False, f"fail-closed: need {cfg.atr_period + 1} completed 15m bars for ATR, have {len(usable)}")
    atr = atr_wilder(usable, cfg.atr_period)[-1]
    s = usable[-1]
    if atr is None or atr <= 0:
        return _stamp(g, False, "fail-closed: ATR undefined or zero", s)
    try:
        tick = cfg.tick_size(instrument)
    except (KeyError, ValueError) as exc:
        return _stamp(g, False, f"fail-closed: {exc}", s)
    slip = cfg.slippage_ticks * tick
    offset = cfg.atr_multiple * atr + slip
    stop = None
    if next_open is not None:
        stop = next_open - offset if side == "long" else next_open + offset
    frame = "stop_from_supplied_next_open" if next_open is not None else "awaiting_next_bar_open"
    return _stamp(g, offset > 0,
                  f"paper stop offset={offset:.4f} = 1.5*ATR({atr:.4f}) + slippage {slip:.4f}; fill frame {frame}; order_quantity=null.",
                  s, offset, {"atr": atr, "offset": offset, "slippage_price": slip,
                              "next_open": None if next_open is None else next_open,
                              "stop_price": stop, "quantity_emitted": False})


# --------------------------------------------------------------------------- evaluation


@dataclass(frozen=True)
class ScorecardResult:
    instrument: str
    direction: str
    verdict: str
    score: int
    config_version: str
    scorecard_hash: str
    decision_hash: str
    evidence_hash: str
    fill_model: str
    paper_only: bool
    as_of: str | None
    gates: tuple[GateStamp, ...]
    blocked_reason: str | None = None
    htf_forming_bar_excluded: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "prototype_version": PROTOTYPE_VERSION,
            "instrument": self.instrument,
            "direction": self.direction,
            "verdict": self.verdict,
            "score": self.score,
            "max_score": 6,
            "config_version": self.config_version,
            "scorecard_hash": self.scorecard_hash,
            "decision_hash": self.decision_hash,
            "evidence_hash": self.evidence_hash,
            "fill_model": self.fill_model,
            "paper_only": True,
            "as_of": self.as_of,
            "blocked_reason": self.blocked_reason,
            "htf_forming_bar_excluded": self.htf_forming_bar_excluded,
            "gates": [g.stamp_dict() for g in self.gates],
            "disclaimer": DISCLAIMER,
        }


def _input_digest(instrument: str, side: str, htf: list[Bar], sig: list[Bar], as_of: datetime | None,
                  next_open: float | None) -> str:
    def rows(bars: list[Bar]) -> list[dict[str, Any]]:
        return [
            {"t": utc_stamp(b.timestamp), "o": b.open, "h": b.high, "l": b.low, "c": b.close,
             "v": b.volume, "tf": b.timeframe, "complete": b.complete}
            for b in sorted(bars, key=lambda b: (b.timeframe, b.timestamp))
        ]
    return sha256_canonical({
        "instrument": instrument, "direction": side, "htf": rows(htf), "signal": rows(sig),
        "as_of": None if as_of is None else utc_stamp(as_of), "next_open": next_open,
    })


def _assemble(cfg: ScorecardConfig, instrument: str, side: str, gates: list[GateStamp], as_of: datetime | None,
              input_digest: str, blocked: str | None, forming: str | None) -> ScorecardResult:
    if tuple(g.gate for g in gates) != GATE_ORDER:
        raise RuntimeError("gate order drifted")
    passed = blocked is None and all(g.passed for g in gates) and len(gates) == 6
    verdict = "PASS" if passed else "FAIL"
    cfg_hash = cfg.scorecard_hash()
    decision_hash = sha256_canonical({
        "config_hash": cfg_hash,
        "instrument": instrument,
        "direction": side,
        "fill_model": cfg.fill_model,
        "verdict": verdict,
        "gates": [g.stamp_dict() for g in gates],
    })
    evidence_hash = sha256_canonical({
        "prototype_version": PROTOTYPE_VERSION,
        "scorecard_hash": cfg_hash,
        "decision_hash": decision_hash,
        "input_digest": input_digest,
        "blocked_reason": blocked,
        "paper_only": True,
    })
    return ScorecardResult(
        instrument=instrument, direction=side, verdict=verdict,
        score=sum(1 for g in gates if g.passed) if blocked is None else 0,
        config_version=cfg.version, scorecard_hash=cfg_hash, decision_hash=decision_hash,
        evidence_hash=evidence_hash, fill_model=cfg.fill_model, paper_only=True,
        as_of=None if as_of is None else utc_stamp(as_of), gates=tuple(gates),
        blocked_reason=blocked, htf_forming_bar_excluded=forming,
    )


def _blocked(cfg: ScorecardConfig, instrument: str, side: str, reason: str, as_of: datetime | None,
             digest: str) -> ScorecardResult:
    gates = [_stamp(g, False, "fail-closed: " + reason) for g in GATE_ORDER]
    return _assemble(cfg, instrument, side, gates, as_of, digest, reason, None)


def evaluate_scorecard(
    instrument: str,
    htf_bars: Any,
    signal_bars: Any,
    direction: str,
    *,
    config: ScorecardConfig | None = None,
    as_of: Any = None,
    next_open: float | None = None,
    kill_switch: KillSwitch | None = None,
) -> ScorecardResult:
    """Score all six gates. PASS only when every gate passes. Bad input -> FAIL, never PASS."""
    cfg = config or default_config()
    switch = kill_switch or default_kill_switch()
    symbol = str(instrument).upper().strip()
    side = str(direction).lower().strip()
    moment: datetime | None = None
    try:
        if as_of is not None:
            moment = _parse_time(as_of)
        htf = _coerce_bars(htf_bars)
        sig = _coerce_bars(signal_bars)
    except InputError as exc:
        cfg_side = side if side in ("long", "short") else "long"
        return _blocked(cfg, symbol, cfg_side, f"invalid input: {exc}", None, sha256_canonical({"invalid": str(exc)}))
    digest = _input_digest(symbol, side, htf, sig, moment, next_open)
    if side not in ("long", "short"):
        return _blocked(cfg, symbol, side, f"direction must be long or short, got {direction!r}", moment, digest)
    # Frozen v1 config is authoritative. A caller-supplied config object is accepted only
    # if it is byte-identical (same scorecard_hash) to the frozen default; anything else
    # fails closed instead of being scored under a non-frozen rule.
    frozen = default_config()
    if cfg.scorecard_hash() != frozen.scorecard_hash():
        return _blocked(frozen, symbol, side,
                        "caller-supplied config differs from the frozen v1 config (override rejected)",
                        moment, digest)
    cfg = frozen
    errors = cfg.rejected_flag_errors()
    if errors:
        return _blocked(cfg, symbol, side, "; ".join(errors), moment, digest)
    if symbol not in cfg.universe or symbol not in UNIVERSE_FREEZE_V1:
        return _blocked(cfg, symbol, side, f"{symbol} is outside the universe freeze v1 {list(UNIVERSE_FREEZE_V1)}", moment, digest)
    if not switch.intact:
        return _blocked(cfg, symbol, side, "kill switch mode is not paper_only", moment, digest)
    if next_open is not None and (not isinstance(next_open, (int, float)) or not math.isfinite(next_open) or next_open <= 0):
        return _blocked(cfg, symbol, side, "next_open must be a positive finite number", moment, digest)
    try:
        forming = latest_forming(htf, "4h", moment)
        gates = [
            gate_htf_regime(htf, side, cfg, moment),
            gate_pullback(sig, side, cfg, moment),
            gate_rsi_macd(sig, side, cfg, moment),
            gate_adx(sig, side, cfg, moment),
            gate_rvol(sig, side, cfg, moment),
            gate_atr(sig, side, instrument=symbol, as_of=moment, next_open=next_open, switch=switch, cfg=cfg),
        ]
    except (InputError, ValueError) as exc:
        return _blocked(cfg, symbol, side, f"invalid input: {exc}", moment, digest)
    return _assemble(cfg, symbol, side, gates, moment, digest, None, None if forming is None else forming.bar_id())


# --------------------------------------------------------------------------- paper webhook


def build_paper_webhook(result: ScorecardResult, kill_switch: KillSwitch | None = None) -> dict[str, Any]:
    """Draft a paper-alert payload. Never armed, never sent, never a live order."""
    switch = kill_switch or default_kill_switch()
    eligible = (
        result.verdict == "PASS"
        and result.score == 6
        and len(result.gates) == 6
        and all(g.passed for g in result.gates)
        and result.fill_model == FILL_MODEL
        and result.paper_only is True
        and result.instrument in UNIVERSE_FREEZE_V1
        and result.blocked_reason is None
        and switch.intact
    )
    by = {g.gate: g for g in result.gates}
    return {
        "schema": "magic-signal-paper-alert-v1",
        "channel": "paper",
        "mode": "paper_only",
        "paper_only": True,
        "destination": None,
        "allowlist": [],
        "eligible": eligible,
        "armed": False,
        "fire": False,
        "dispatch_blocked": True,
        "block_reason": "kill switch blocks webhook_arm",
        "instrument": result.instrument,
        "direction": result.direction,
        "verdict": result.verdict,
        "score": f"{result.score}/6",
        "scorecard_hash": result.scorecard_hash,
        "decision_hash": result.decision_hash,
        "evidence_hash": result.evidence_hash,
        "fill_model": result.fill_model,
        "order_quantity": None,
        "live_order": False,
        "bars": {
            "htf_4h_bar": by["htf_ema_regime"].bar,
            "htf_4h_close_timestamp": by["htf_ema_regime"].timestamp,
            "signal_15m_bar": by["ema21_pullback"].bar,
            "signal_15m_close_timestamp": by["ema21_pullback"].timestamp,
        },
        "gates": [g.stamp_dict() for g in result.gates],
        "disclaimer": DISCLAIMER,
    }


def snapshot_is_intact(snapshot: dict[str, Any]) -> tuple[bool, str]:
    """Recompute the decision hash of a snapshot dict and check internal consistency."""
    try:
        gates = snapshot["gates"]
        if [g["gate"] for g in gates] != list(GATE_ORDER):
            return False, "gate order/count mismatch"
        expect_pass = all(bool(g["passed"]) for g in gates) and snapshot.get("blocked_reason") is None
        if (snapshot["verdict"] == "PASS") != expect_pass:
            return False, "verdict inconsistent with gate stamps"
        recomputed = sha256_canonical({
            "config_hash": snapshot["scorecard_hash"],
            "instrument": snapshot["instrument"],
            "direction": snapshot["direction"],
            "fill_model": snapshot["fill_model"],
            "verdict": snapshot["verdict"],
            "gates": gates,
        })
        if recomputed != snapshot["decision_hash"]:
            return False, "decision_hash mismatch (snapshot altered)"
        if snapshot.get("paper_only") is not True:
            return False, "snapshot is not paper_only"
    except (KeyError, TypeError) as exc:
        return False, f"snapshot malformed: {exc}"
    return True, "ok"


# --------------------------------------------------------------------------- CLI


def load_fixture(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def evaluate_fixture(payload: dict[str, Any]) -> ScorecardResult:
    return evaluate_scorecard(
        payload.get("instrument", ""),
        payload.get("htf_bars", []),
        payload.get("signal_bars", []),
        payload.get("direction", "long"),
        as_of=payload.get("as_of"),
        next_open=payload.get("next_open"),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Magic Signal 6-point scorecard (paper-only prototype)")
    ap.add_argument("fixture", help="JSON fixture with instrument, direction, htf_bars, signal_bars")
    ap.add_argument("--webhook", action="store_true", help="also print the unarmed paper webhook draft")
    args = ap.parse_args(argv)
    result = evaluate_fixture(load_fixture(args.fixture))
    out: dict[str, Any] = {"scorecard": result.to_dict()}
    if args.webhook:
        out["paper_webhook"] = build_paper_webhook(result)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
