"""Measure the price path after a confirmed signal without changing strategy state."""
from dataclasses import dataclass

from market import BAR

FORWARD_BARS = 12


@dataclass(frozen=True, slots=True)
class ForwardMove:
    forward_status: str
    next_open: float | None = None
    risk_points: float | None = None
    favorable_r: float | None = None
    adverse_r: float | None = None
    close_r: float | None = None


def evaluate(signal, candles, period_end):
    """Measure the next 60 minutes, ending before the next evaluation period."""
    if signal.time + FORWARD_BARS * BAR > period_end:
        return ForwardMove("outside_period")
    bars = [candles.get(signal.time + offset * BAR) for offset in range(FORWARD_BARS)]
    if any(bar is None for bar in bars):
        return ForwardMove("insufficient_bars")

    entry = bars[0].open
    direction = 1 if signal.side == "long" else -1
    stop = signal.invalidation
    risk = direction * (entry - stop)
    if risk <= 0:
        return ForwardMove("entry_at_or_beyond_invalidation", entry)

    target = round(entry + direction * risk, 8)
    status = "neither"
    favorable, adverse = 0.0, 0.0
    for bar in bars:
        best = bar.high - entry if direction == 1 else entry - bar.low
        worst = entry - bar.low if direction == 1 else bar.high - entry
        favorable = max(favorable, best)
        adverse = max(adverse, worst)
        if status != "neither":
            continue

        target_hit = bar.high >= target if direction == 1 else bar.low <= target
        stop_hit = bar.low <= stop if direction == 1 else bar.high >= stop
        if direction * (bar.open - target) >= 0:
            status = "target_first"
        elif direction * (bar.open - stop) <= 0:
            status = "invalidation_first"
        elif target_hit and stop_hit:
            status = "same_bar"
        elif target_hit:
            status = "target_first"
        elif stop_hit:
            status = "invalidation_first"

    return ForwardMove(
        status, entry, round(risk, 8), round(favorable / risk, 6),
        round(adverse / risk, 6), round(direction * (bars[-1].close - entry) / risk, 6),
    )
