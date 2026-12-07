"""BTCUSDT USDⓈ-M trade-price candles from Binance Futures."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import csv
import gzip
import json
import math
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BAR = 300_000
API = "https://fapi.binance.com/fapi/v1"
TAIPEI = timezone(timedelta(hours=8))
FIELDS = ("open_ms", "open", "high", "low", "close")


@dataclass(frozen=True, slots=True)
class Candle:
    open_ms: int
    open: float
    high: float
    low: float
    close: float
    duration: int = BAR

    @property
    def end(self):
        return self.open_ms + self.duration

    def values(self):
        return self.open_ms, self.open, self.high, self.low, self.close


def parse_candle(values):
    bar = Candle(int(values[0]), *(float(value) for value in values[1:5]))
    prices = bar.values()[1:]
    if (
        bar.open_ms % BAR
        or any(not math.isfinite(value) or value <= 0 for value in prices)
        or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
    ):
        raise ValueError(f"Invalid 5m candle at {bar.open_ms}")
    return bar


def format_time(ms, tz=TAIPEI):
    return datetime.fromtimestamp(ms / 1000, tz).isoformat(timespec="seconds")


def date_ms(value):
    day = date.fromisoformat(value)
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000)


def request_json(path, **params):
    url = f"{API}/{path}"
    if params:
        url += "?" + urlencode(params)
    for attempt in range(5):
        try:
            request = Request(url, headers={"User-Agent": "btcusdt-discord-alerts/1.0"})
            with urlopen(request, timeout=18) as response:
                return json.load(response)
        except HTTPError as exc:
            if (exc.code != 429 and exc.code < 500) or attempt == 4:
                raise
            retry_after = exc.headers.get("Retry-After", "")
            delay = int(retry_after) if retry_after.isdigit() else 2 ** attempt
            time.sleep(delay)
        except (URLError, TimeoutError, OSError):
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)


def last_closed_boundary():
    now = int(request_json("time")["serverTime"])
    return now - now % BAR


def fetch_candles(start, end):
    """Request open times in [start, end), using bounded chronological pages."""
    if start % BAR or end % BAR or start > end:
        raise ValueError("Binance history requires aligned dates in chronological order.")
    while start < end:
        page_end = min(end, start + 1000 * BAR)
        rows = request_json(
            "klines", symbol="BTCUSDT", interval="5m",
            startTime=start, endTime=page_end - 1, limit=(page_end - start) // BAR,
        )
        expected = start
        for row in rows:
            bar = parse_candle(row)
            if bar.open_ms != expected or row[6] != bar.end - 1 or bar.open_ms >= page_end:
                raise ValueError(f"Unexpected Binance candle at {format_time(expected)}.")
            expected += BAR
            yield bar
        if expected != page_end:
            raise ValueError(f"Missing Binance 5m candle from {format_time(expected)}.")
        start = page_end


def download(start, end, output):
    if end > last_closed_boundary():
        raise ValueError("The requested range includes a candle that has not closed.")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    handle = NamedTemporaryFile(
        mode="w", newline="", encoding="utf-8", dir=output.parent,
        prefix=output.name + ".", suffix=".tmp", delete=False,
    )
    temp = Path(handle.name)
    count = 0
    try:
        with handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(FIELDS)
            for bar in fetch_candles(start, end):
                writer.writerow(bar.values())
                count += 1
        temp.replace(output)
    finally:
        temp.unlink(missing_ok=True)
    return count


def read_candles(path):
    open_csv = gzip.open if str(path).endswith(".gz") else open
    with open_csv(path, "rt", newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        if tuple(next(reader, [])) != FIELDS:
            raise ValueError("Expected a CSV created by the download command.")
        for row in reader:
            yield parse_candle(row)
