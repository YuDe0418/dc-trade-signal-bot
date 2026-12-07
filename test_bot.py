import json
import sqlite3
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bot import discord_payload, flush_alerts, initialize, sync_market
from evaluation import FORWARD_BARS, evaluate
from market import BAR, Candle
from strategy import Strategy, Structure, Swing


def sequence(side):
    prices = [
        (105, 107, 102, 106), (106, 107, 99, 103), (103, 106, 102, 105),
        (105, 111, 104, 110), (110, 114, 109, 113), (113, 114, 108, 111),
    ]
    if side == "short":
        prices = [(200 - o, 200 - low, 200 - high, 200 - c) for o, high, low, c in prices]
    return [Candle(i * BAR, *row) for i, row in enumerate(prices)]


def seeded(side):
    engine = Strategy()
    engine.bias, engine.bias_time = side, 0
    if side == "long":
        engine.quarter_structure.low = Swing(100, -3 * BAR, 0)
        engine.five_structure.high = Swing(108, -BAR, 0)
    else:
        engine.quarter_structure.high = Swing(100, -3 * BAR, 0)
        engine.five_structure.low = Swing(92, -BAR, 0)
    return engine


class StrategyTests(unittest.TestCase):
    def test_pivot_is_published_only_at_second_right_close(self):
        tracker = Structure()
        for index, high in enumerate((101, 102, 106, 104, 103)):
            tracker.confirm(Candle(index * BAR, 100, high, 99, 100))
            if index < 4:
                self.assertIsNone(tracker.high)
        self.assertEqual(tracker.high.time, 2 * BAR)
        self.assertEqual(tracker.high.confirmed, 5 * BAR)

    def test_both_directions_wait_for_setup_retest(self):
        for side in ("long", "short"):
            with self.subTest(side=side):
                engine = seeded(side)
                out = [engine.update(bar) for bar in sequence(side)]
                self.assertEqual(out[:4], [None] * 4)
                self.assertEqual(out[4].stage, "watch")
                self.assertEqual(out[5].stage, "confirmed")
                self.assertEqual(out[4].mss_time, 4 * BAR)
                self.assertEqual(out[5].side, side)
                self.assertEqual(out[5].time, 6 * BAR)
                self.assertIn("回踩確認", discord_payload(out[5])["embeds"][0]["title"])

    def test_invalidation_wins_when_retest_and_stop_share_the_bar(self):
        engine = seeded("long")
        bars = sequence("long")
        for bar in bars[:-1]:
            engine.update(bar)
        last = bars[-1]
        self.assertIsNone(engine.update(Candle(last.open_ms, last.open, last.high, 99, last.close)))
        self.assertIsNone(engine.active)

    def test_missing_bar_is_not_aggregated(self):
        engine = Strategy()
        bars = sequence("long")
        engine.update(bars[0])
        with self.assertRaisesRegex(ValueError, "contiguous"):
            engine.update(bars[2])

    def test_min_fvg_width_waits_for_next_gap(self):
        engine = seeded("long")
        engine.min_fvg_atr = 0.35
        engine.true_ranges.extend([10] * engine.true_ranges.maxlen)
        for bar in sequence("long")[:-1]:
            self.assertIsNone(engine.update(bar))
        watch = engine.update(Candle(5 * BAR, 115, 118, 115, 117))
        self.assertEqual(watch.fvg_low, 111)
        self.assertEqual(watch.fvg_high, 115)
        self.assertGreaterEqual(watch.fvg_width_atr, 0.35)
        self.assertGreater(watch.mss_body_atr, 0)
        result = engine.update(Candle(6 * BAR, 117, 119, 114, 118))
        self.assertEqual(result.stage, "confirmed")
        self.assertEqual(result.mss_body_atr, watch.mss_body_atr)


class ForwardMoveTests(unittest.TestCase):
    def measure(self, initial_bars, side="long", stop=90, period_end=None):
        start = BAR
        rows = initial_bars + [(100, 103, 99, 101)] * (FORWARD_BARS - len(initial_bars))
        candles = {
            start + index * BAR: Candle(start + index * BAR, *row)
            for index, row in enumerate(rows)
        }
        signal = SimpleNamespace(time=start, side=side, invalidation=stop)
        if period_end is None:
            period_end = start + FORWARD_BARS * BAR
        return evaluate(signal, candles, period_end)

    def test_next_open_defines_r_and_short_target(self):
        result = self.measure([(100, 104, 89, 95)], side="short", stop=110)
        self.assertEqual(result.forward_status, "target_first")
        self.assertEqual(result.next_open, 100)
        self.assertEqual(result.favorable_r, 1.1)
        self.assertEqual(result.adverse_r, 0.4)

    def test_same_bar_is_ambiguous_unless_open_already_hit(self):
        result = self.measure([(100, 112, 89, 105)])
        self.assertEqual(result.forward_status, "same_bar")
        result = self.measure([(100, 104, 95, 102), (111, 114, 88, 101)])
        self.assertEqual(result.forward_status, "target_first")

    def test_follow_through_stays_in_evaluation_period(self):
        result = self.measure([(100, 112, 89, 105)], period_end=FORWARD_BARS * BAR)
        self.assertEqual(result.forward_status, "outside_period")
        self.assertIsNone(result.close_r)

    def test_open_at_invalidation_has_no_r(self):
        result = self.measure([(90, 92, 88, 91)])
        self.assertEqual(result.forward_status, "entry_at_or_beyond_invalidation")
        self.assertIsNone(result.favorable_r)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.now = time.time_ns() // 1_000_000

    def queue(self, status="pending"):
        self.db.execute(
            "INSERT INTO alerts VALUES (?, ?, ?, ?, ?)",
            ("alert", self.now, json.dumps({"content": "test"}), status, 0),
        )
        self.db.commit()

    @patch("bot.post_discord", return_value=("sent", 0))
    def test_delivered_alert_is_not_sent_twice(self, send):
        self.queue()
        flush_alerts(self.db, "mock", BAR)
        initialize(self.db)
        flush_alerts(self.db, "mock", BAR)
        send.assert_called_once()

    @patch("bot.post_discord")
    def test_interrupted_post_is_retained_for_review(self, send):
        self.queue("sending")
        initialize(self.db)
        flush_alerts(self.db, "mock", BAR)
        self.assertEqual(self.db.execute("SELECT status FROM alerts").fetchone()[0], "uncertain")
        send.assert_not_called()

    @patch("bot.post_discord", return_value=("pending", 60))
    def test_rate_limit_waits_before_other_posts(self, send):
        self.queue()
        self.db.execute("INSERT INTO alerts VALUES ('new', ?, '{}', 'pending', 0)", (self.now + 1,))
        self.db.commit()
        flush_alerts(self.db, "mock", BAR)
        flush_alerts(self.db, "mock", BAR)
        send.assert_called_once()

    @patch("bot.fetch_candles")
    def test_live_sync_stores_candles_and_each_signal_once(self, fetch):
        engine = seeded("long")
        bars = sequence("long")
        for bar in bars[:3]:
            engine.update(bar)
            self.db.execute("INSERT INTO candles VALUES (?, ?, ?, ?, ?)", bar.values())
        fetch.return_value = iter(bars[3:])
        sync_market(self.db, engine, 6 * BAR, 6 * BAR)
        sync_market(self.db, engine, 6 * BAR, 6 * BAR)
        self.assertEqual(self.db.execute("SELECT count(*) FROM candles").fetchone()[0], 6)
        self.assertEqual(self.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 2)
        fetch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
