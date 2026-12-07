"""Deterministic SMC/ICT signal rules for closed BTCUSDT candles."""
from collections import deque
from dataclasses import dataclass

from market import BAR, Candle

VERSION = "btc-ict-v1"
PIVOT_SIDE = 2
MSS_WAIT = 6 * BAR
FVG_WAIT = 3 * BAR
RETEST_WAIT = 12 * BAR
ATR_PERIOD = 14


@dataclass(slots=True)
class Swing:
    price: float
    time: int
    confirmed: int
    taken: bool = False


class Structure:
    def __init__(self):
        self.bars = deque(maxlen=2 * PIVOT_SIDE + 1)
        self.high = None
        self.low = None

    def confirm(self, bar):
        self.bars.append(bar)
        if len(self.bars) < self.bars.maxlen:
            return
        bars = list(self.bars)
        pivot = bars.pop(PIVOT_SIDE)
        if all(pivot.high > other.high for other in bars):
            self.high = Swing(pivot.high, pivot.open_ms, bar.end)
        if all(pivot.low < other.low for other in bars):
            self.low = Swing(pivot.low, pivot.open_ms, bar.end)


class Aggregator:
    def __init__(self, duration):
        self.duration = duration
        self.bars = []

    def update(self, bar):
        if bar.open_ms % self.duration == 0:
            self.bars.clear()
        if self.bars or bar.open_ms % self.duration == 0:
            self.bars.append(bar)
        if bar.end % self.duration or len(self.bars) != self.duration // BAR:
            return None
        return Candle(
            self.bars[0].open_ms,
            self.bars[0].open,
            max(item.high for item in self.bars),
            min(item.low for item in self.bars),
            bar.close,
            self.duration,
        )


@dataclass(slots=True)
class Setup:
    side: str
    sweep_time: int
    level: Swing
    invalidation: float
    target: Swing
    bias_time: int
    mss_time: int | None = None
    fvg_time: int | None = None
    fvg_low: float | None = None
    fvg_high: float | None = None
    mss_body_atr: float | None = None
    fvg_width_atr: float | None = None


@dataclass(frozen=True, slots=True)
class Signal:
    id: str
    stage: str
    side: str
    time: int
    close: float
    bias_time: int
    sweep_time: int
    sweep_level: float
    sweep_pivot_time: int
    sweep_pivot_confirmed: int
    mss_time: int
    mss_level: float
    mss_pivot_time: int
    mss_pivot_confirmed: int
    fvg_time: int
    fvg_low: float
    fvg_high: float
    invalidation: float
    mss_body_atr: float | None = None
    fvg_width_atr: float | None = None


class Strategy:
    def __init__(self, min_fvg_atr=0.0):
        self.min_fvg_atr = min_fvg_atr
        self.hour = Aggregator(12 * BAR)
        self.quarter = Aggregator(3 * BAR)
        self.hour_structure = Structure()
        self.quarter_structure = Structure()
        self.five_structure = Structure()
        self.recent = deque(maxlen=3)
        self.true_ranges = deque(maxlen=ATR_PERIOD)
        self.atr = None
        self.bias = None
        self.bias_time = None
        self.active = None
        self.last_end = None
        self.previous_hour_close = None

    def update(self, bar):
        if self.last_end is not None and bar.open_ms != self.last_end:
            raise ValueError(f"Expected contiguous 5m candle at {self.last_end}; got {bar.open_ms}.")
        self.last_end = bar.end
        previous = self.recent[-1] if self.recent else None
        if previous:
            self.true_ranges.append(max(
                bar.high - bar.low, abs(bar.high - previous.close), abs(bar.low - previous.close),
            ))
        if len(self.true_ranges) == ATR_PERIOD:
            self.atr = sum(self.true_ranges) / ATR_PERIOD
        self.recent.append(bar)
        hourly = self.hour.update(bar)
        if hourly:
            self.update_bias(hourly)
        quarter = self.quarter.update(bar)
        self.five_structure.confirm(bar)
        if quarter:
            self.detect_sweep(quarter)
        if self.active and self.active.sweep_time < bar.end:
            return self.advance(bar, previous)
        return None

    def update_bias(self, bar):
        high, low = self.hour_structure.high, self.hour_structure.low
        previous = self.previous_hour_close
        if high and not high.taken and previous <= high.price < bar.close:
            high.taken = True
            self.bias, self.bias_time = "long", bar.end
        elif low and not low.taken and previous >= low.price > bar.close:
            low.taken = True
            self.bias, self.bias_time = "short", bar.end
        self.hour_structure.confirm(bar)
        self.previous_hour_close = bar.close

    def detect_sweep(self, bar):
        high, low = self.quarter_structure.high, self.quarter_structure.low
        if low and not low.taken and bar.low < low.price:
            low.taken = True
            target = self.five_structure.high
            if self.bias == "long" and target and low.price < bar.close <= target.price:
                self.active = Setup("long", bar.end, low, bar.low, target, self.bias_time)
        if high and not high.taken and bar.high > high.price:
            high.taken = True
            target = self.five_structure.low
            if self.bias == "short" and target and target.price <= bar.close < high.price:
                self.active = Setup("short", bar.end, high, bar.high, target, self.bias_time)
        self.quarter_structure.confirm(bar)

    def advance(self, bar, previous):
        setup = self.active
        long = setup.side == "long"
        crossed_extreme = bar.low <= setup.invalidation if long else bar.high >= setup.invalidation
        if self.bias != setup.side or crossed_extreme:
            self.active = None
            return None

        if setup.mss_time is None:
            if bar.end - setup.sweep_time > MSS_WAIT:
                self.active = None
            elif (
                previous.close <= setup.target.price < bar.close if long
                else previous.close >= setup.target.price > bar.close
            ):
                setup.mss_time = bar.end
                body = bar.close - bar.open if long else bar.open - bar.close
                setup.mss_body_atr = body / self.atr if self.atr else None
            return None

        if setup.fvg_time is None:
            if bar.end - setup.mss_time > FVG_WAIT:
                self.active = None
                return None
            first = self.recent[0]
            lower, upper = (first.high, bar.low) if long else (bar.high, first.low)
            if lower >= upper:
                return None
            width_atr = (upper - lower) / self.atr if self.atr else None
            if self.min_fvg_atr and (width_atr is None or width_atr < self.min_fvg_atr):
                return None
            setup.fvg_time = bar.end
            setup.fvg_low, setup.fvg_high = lower, upper
            setup.fvg_width_atr = width_atr
            return self.signal(setup, "watch", bar)

        if bar.end - setup.fvg_time > RETEST_WAIT:
            self.active = None
            return None
        overlaps = bar.low <= setup.fvg_high and bar.high >= setup.fvg_low
        closes_outside = bar.close > setup.fvg_high if long else bar.close < setup.fvg_low
        if overlaps and closes_outside:
            self.active = None
            return self.signal(setup, "confirmed", bar)
        return None

    @staticmethod
    def signal(setup, stage, bar):
        return Signal(
            f"{VERSION}-{setup.side}-{setup.sweep_time}-{stage}",
            stage, setup.side, bar.end, bar.close, setup.bias_time,
            setup.sweep_time, setup.level.price, setup.level.time, setup.level.confirmed,
            setup.mss_time, setup.target.price, setup.target.time, setup.target.confirmed,
            setup.fvg_time, setup.fvg_low, setup.fvg_high, setup.invalidation,
            setup.mss_body_atr, setup.fvg_width_atr,
        )
