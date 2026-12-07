"""Historical replay and Discord alerts for BTCUSDT perpetual."""
import argparse
from collections import Counter
from contextlib import closing, contextmanager
import csv
from dataclasses import asdict, fields
from datetime import timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from evaluation import ForwardMove, evaluate
from market import (
    BAR, Candle, date_ms, download, fetch_candles, format_time, last_closed_boundary,
    read_candles,
)
from strategy import Signal, Strategy, VERSION

SYMBOL = "BTCUSDT"
CHART = "https://www.tradingview.com/chart/?symbol=BINANCE%3ABTCUSDT.P&interval=5"
TIME_FIELDS = (
    "bias_time", "sweep_time", "sweep_pivot_time", "sweep_pivot_confirmed",
    "mss_time", "mss_pivot_time", "mss_pivot_confirmed", "fvg_time",
)
LABEL = {"watch": "觀察中", "confirmed": "回踩確認"}
SIDE = {"long": "多方", "short": "空方"}


def replay(args):
    start, end = date_ms(args.start), date_ms(args.end)
    split = date_ms(args.split) if args.split else end
    if not start < end or not start < split <= end:
        raise ValueError("日期需符合 start < split <= end。")
    if Path(args.input).resolve() == Path(args.output).resolve():
        raise ValueError("訊號輸出路徑必須與歷史行情路徑不同。")
    engine = Strategy(min_fvg_atr=args.min_fvg_atr)
    signals = []
    count = Counter()
    candles_by_open = {}
    first = None
    last = None
    for bar in read_candles(args.input):
        if first is None:
            first = bar.open_ms
        if bar.open_ms >= end:
            break
        signal = engine.update(bar)
        last = bar.end
        if bar.open_ms >= start:
            candles_by_open[bar.open_ms] = bar
        if signal and start <= signal.time < end:
            cohort = "development" if signal.time < split else "validation"
            count[cohort, signal.stage, signal.side] += 1
            signals.append((cohort, signal))
    if first is None or first > start or last is None or last < end:
        raise ValueError("行情涵蓋範圍不足，請下載包含整個重播期間的資料。")

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    headers = ["period", "min_fvg_atr", "time_utc", "time_taipei"]
    headers += [item.name for item in fields(Signal) if item.name != "time"]
    headers += [item.name for item in fields(ForwardMove)]
    with output.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers, lineterminator="\n")
        writer.writeheader()
        for cohort, signal in signals:
            row = asdict(signal)
            row.pop("time")
            row["period"] = cohort
            row["min_fvg_atr"] = args.min_fvg_atr
            row["time_utc"] = format_time(signal.time, timezone.utc)
            row["time_taipei"] = format_time(signal.time)
            for key in TIME_FIELDS:
                row[key] = format_time(row[key])
            if signal.stage == "confirmed":
                period_end = split if cohort == "development" else end
                row.update(asdict(evaluate(signal, candles_by_open, period_end)))
            writer.writerow(row)
    print(f"{len(candles_by_open):,} 根 5m K 線；{len(signals)} 筆通知事件")
    for (cohort, stage, side), total in sorted(count.items()):
        print(f"{cohort:11s} {LABEL[stage]} {SIDE[side]} {total}")
    print(output)


def discord_payload(signal):
    mss_strength = "暖機中" if signal.mss_body_atr is None else f"{signal.mss_body_atr:.2f} × ATR"
    fvg_width = "暖機中" if signal.fvg_width_atr is None else f"{signal.fvg_width_atr:.2f} × ATR"
    return {
        "username": "BTCUSDT ICT 通知",
        "allowed_mentions": {"parse": []},
        "embeds": [{
            "title": f"{SYMBOL} 永續｜{SIDE[signal.side]}｜{LABEL[signal.stage]}",
            "url": CHART,
            "color": 0x33B48A if signal.side == "long" else 0xDC6676,
            "description": (
                f"15m 掃蕩 **{signal.sweep_level:,.2f}** → "
                f"5m MSS 突破 **{signal.mss_level:,.2f}** → "
                f"{'等待 FVG 回踩' if signal.stage == 'watch' else 'FVG 回踩收盤成立'}"
            ),
            "fields": [
                {"name": "台灣時間", "value": format_time(signal.time), "inline": False},
                {"name": "FVG", "value": f"{signal.fvg_low:,.2f} – {signal.fvg_high:,.2f}", "inline": True},
                {"name": "失效價", "value": f"{signal.invalidation:,.2f}", "inline": True},
                {"name": "訊號收盤", "value": f"{signal.close:,.2f}", "inline": True},
                {"name": "MSS 實體／FVG 寬度", "value": f"{mss_strength}／{fvg_width}", "inline": False},
            ],
            "footer": {"text": f"Binance USDⓈ-M · {signal.id}"},
        }],
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def webhook_url():
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    pattern = r"https://discord\.com/api/(?:v[0-9]+/)?webhooks/[0-9]+/[A-Za-z0-9_-]+/?"
    if not re.fullmatch(pattern, url):
        raise ValueError("DISCORD_WEBHOOK_URL 必須是 discord.com 的 Webhook 網址。")
    return url.rstrip("/") + "?wait=true"


def post_discord(url, payload):
    """Return delivery status. Unknown delivery is kept for manual review."""
    request = Request(
        url, data=payload.encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "btcusdt-discord-alerts/1.0"},
        method="POST",
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=12) as response:
            if 200 <= response.status < 300:
                return "sent", 0
            return "uncertain", 0
    except HTTPError as exc:
        with exc:
            if exc.code == 429:
                try:
                    seconds = float(exc.headers.get("Retry-After") or json.load(exc)["retry_after"])
                    return "pending", min(3600, max(1, seconds))
                except (ValueError, TypeError, KeyError):
                    return "pending", 5
            return ("uncertain" if exc.code >= 500 or exc.code == 408 else "failed"), 0
    except (URLError, TimeoutError, OSError):
        return "uncertain", 0


@contextmanager
def single_monitor(path):
    # A separate SQLite file keeps an OS-held lock for this monitor's lifetime.
    lock_path = path.with_name(path.name + ".lock")
    with closing(sqlite3.connect(lock_path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise ValueError("已有監控程式使用這個資料庫，或鎖定檔無法開啟。") from exc
        yield


def initialize(db):
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS config (version TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS candles (
          open_ms INTEGER PRIMARY KEY, open REAL, high REAL, low REAL, close REAL
        );
        CREATE TABLE IF NOT EXISTS alerts (
          id TEXT PRIMARY KEY, event_ms INTEGER NOT NULL, payload TEXT NOT NULL,
          status TEXT NOT NULL, available_ms INTEGER NOT NULL
        );
    """)
    with db:
        db.execute("INSERT INTO config SELECT ? WHERE NOT EXISTS (SELECT 1 FROM config)", (VERSION,))
        if db.execute("SELECT version FROM config").fetchall() != [(VERSION,)]:
            raise ValueError("策略版本與資料庫不同，請指定新的 --db 路徑。")
        unknown = db.execute("UPDATE alerts SET status='uncertain' WHERE status='sending'").rowcount
    if unknown:
        print(f"有 {unknown} 則通知在上次中斷時尚未確認送達，請依事件 ID 檢查 Discord。", flush=True)


def flush_alerts(db, url, max_age):
    now = time.time_ns() // 1_000_000
    with db:
        db.execute(
            "UPDATE alerts SET status='expired' WHERE status='pending' AND event_ms < ?",
            (now - max_age,),
        )
    rows = db.execute(
        "SELECT id, payload, available_ms FROM alerts WHERE status='pending' ORDER BY event_ms",
    ).fetchall()
    for alert_id, payload, available in rows:
        if available > time.time_ns() // 1_000_000:
            break
        if url is None:
            print(payload, flush=True)
            status, delay = "preview", 0
        else:
            with db:
                db.execute("UPDATE alerts SET status='sending' WHERE id=?", (alert_id,))
            status, delay = post_discord(url, payload)
            print(f"{alert_id} {status}", flush=True)
        with db:
            db.execute(
                "UPDATE alerts SET status=?, available_ms=? WHERE id=?",
                (status, time.time_ns() // 1_000_000 + int(delay * 1000), alert_id),
            )
        if status == "pending":
            break


def sync_market(db, engine, boundary, max_age):
    bootstrap = engine.last_end is None
    start = boundary - 7 * 24 * 12 * BAR if bootstrap else engine.last_end
    if start >= boundary:
        return 0
    # Read the complete delta before mutating the strategy or its persisted state.
    bars = list(fetch_candles(start, boundary))
    with db:
        for bar in bars:
            signal = engine.update(bar)
            db.execute("INSERT INTO candles VALUES (?, ?, ?, ?, ?)", bar.values())
            if signal and not bootstrap and signal.time >= boundary - max_age:
                payload = json.dumps(discord_payload(signal), ensure_ascii=False)
                db.execute(
                    "INSERT OR IGNORE INTO alerts VALUES (?, ?, ?, 'pending', 0)",
                    (signal.id, signal.time, payload),
                )
    return len(bars)


def monitor(args):
    url = webhook_url() if args.send else None
    name = args.db or ("btc_alerts.sqlite3" if args.send else "btc_alerts_preview.sqlite3")
    path = Path(name).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = Strategy()
    max_age = args.max_age * 60_000
    with single_monitor(path), closing(sqlite3.connect(path)) as db:
        initialize(db)
        for row in db.execute("SELECT * FROM candles ORDER BY open_ms"):
            engine.update(Candle(*row))
        print(f"{SYMBOL}｜{'Discord 通知' if args.send else '本機預覽'}", flush=True)
        while True:
            try:
                boundary = last_closed_boundary()
                count = sync_market(db, engine, boundary, max_age)
                if count:
                    print(f"更新 {count} 根 5m K 線，已處理至 {format_time(boundary)}", flush=True)
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                print(f"行情暫時無法更新：{exc}", file=sys.stderr, flush=True)
                if args.once:
                    return 1
            flush_alerts(db, url, max_age)
            if args.once:
                return 0
            time.sleep(args.poll)


def positive_int(value):
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError("必須大於 0")
    return result


def nonnegative_float(value):
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise argparse.ArgumentTypeError("須為大於或等於 0 的有限數字")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    downloader = actions.add_parser("download", help="下載指定 UTC 日期範圍的 5m 歷史 K 線")
    downloader.add_argument("--start", required=True)
    downloader.add_argument("--end", required=True, help="結束日期，不含當日")
    downloader.add_argument("--output", default="btcusdt_5m.csv")
    simulator = actions.add_parser("replay", help="重播歷史訊號並輸出 CSV")
    simulator.add_argument("--input", default="btcusdt_5m.csv")
    simulator.add_argument("--start", required=True)
    simulator.add_argument("--end", required=True)
    simulator.add_argument("--split", help="獨立驗證開始日期，UTC")
    simulator.add_argument("--min-fvg-atr", type=nonnegative_float, default=0.0,
                           help="以 ATR 倍數設定 FVG 最小寬度，預設 0")
    simulator.add_argument("--output", default="btcusdt_signals.csv")
    watcher = actions.add_parser("monitor", help="監控 Binance 已收盤 K 線")
    watcher.add_argument("--send", action="store_true", help="讀取 DISCORD_WEBHOOK_URL 並啟用推播")
    watcher.add_argument("--db")
    watcher.add_argument("--once", action="store_true", help="只同步一輪")
    watcher.add_argument("--poll", type=positive_int, default=15, help="輪詢秒數")
    watcher.add_argument("--max-age", type=positive_int, default=30, help="補發上限分鐘")
    args = parser.parse_args()
    try:
        if args.action == "download":
            start, end = date_ms(args.start), date_ms(args.end)
            if start >= end:
                raise ValueError("開始日期必須早於結束日期。")
            print(f"已下載 {download(start, end, args.output):,} 根 5m K 線至 {args.output}")
        elif args.action == "replay":
            replay(args)
        else:
            return monitor(args)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
