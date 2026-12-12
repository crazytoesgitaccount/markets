"""Fetch daily history for every instrument and write docs/data.json.

For each instrument it reports the latest level plus the change versus:
  * the previous close (1D)
  * the last close on or before 7 calendar days ago (1W)
  * the last close BEFORE the most recent FOMC decision day (FOMC),
    so the move includes the market's reaction to the decision.

Yields change in basis points; everything else in percent.
Each instrument lists sources in order of preference; the first that works wins.
"""
import datetime as dt
import json
import sys
from pathlib import Path

import requests

# FOMC decision days (second day of each meeting). Add new years as the Fed publishes them:
# https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
FOMC = [
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18",
    "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    # 2027 per the Fed's revised calendar of Nov 12, 2026 (from search results; check against
    # the Fed page). Oct 26-27 is strategy-only with no policy decision, so it is left out.
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
    "2027-07-28", "2027-09-15", "2027-11-17",
]

# (group, label, kind, decimals, [(source, symbol), ...])
# kind "yield" -> change in bp; "price" -> change in %.
INSTRUMENTS = [
    ("Rates", "US 2Y",   "yield", 3, [("cnbc", "US2Y"), ("yahoo", "2YY=F")]),
    ("Rates", "US 10Y",  "yield", 3, [("cnbc", "US10Y"), ("yahoo", "^TNX")]),
    ("Rates", "UK 2Y",   "yield", 3, [("cnbc", "UK2Y-GB")]),
    ("Rates", "UK 10Y",  "yield", 3, [("cnbc", "UK10Y-GB")]),
    ("Rates", "JP 2Y",   "yield", 3, [("cnbc", "JP2Y-JP")]),
    ("Rates", "JP 10Y",  "yield", 3, [("cnbc", "JP10Y-JP")]),
    ("Rates", "DE 2Y",   "yield", 3, [("cnbc", "DE2Y-DE")]),
    ("Rates", "DE 10Y",  "yield", 3, [("cnbc", "DE10Y-DE")]),
    ("FX", "EURUSD", "price", 4, [("yahoo", "EURUSD=X"), ("cnbc", "EUR=")]),
    ("FX", "GBPUSD", "price", 4, [("yahoo", "GBPUSD=X"), ("cnbc", "GBP=")]),
    ("FX", "USDJPY", "price", 2, [("yahoo", "JPY=X"), ("cnbc", "JPY=")]),
    ("FX", "USDMXN", "price", 3, [("yahoo", "MXN=X"), ("cnbc", "MXN=")]),
    ("FX", "USDCAD", "price", 4, [("yahoo", "CAD=X"), ("cnbc", "CAD=")]),
    ("Equities", "S&P 500",       "price", 0, [("yahoo", "^GSPC"), ("cnbc", ".SPX")]),
    ("Equities", "Nasdaq",        "price", 0, [("yahoo", "^IXIC"), ("cnbc", ".IXIC")]),
    ("Equities", "TOPIX",         "price", 0, [("cnbc", ".TOPX"), ("yahoo", "1306.T")]),
    ("Equities", "Euro Stoxx 50", "price", 0, [("yahoo", "^STOXX50E"), ("cnbc", ".STOXX50E")]),
    ("Commodities", "Gold",      "price", 0, [("yahoo", "GC=F"), ("cnbc", "@GC.1")]),
    ("Commodities", "WTI oil",   "price", 2, [("yahoo", "CL=F"), ("cnbc", "@CL.1")]),
    ("Commodities", "Bitcoin",   "price", 0, [("yahoo", "BTC-USD"), ("cnbc", "BTC.CM=")]),
]

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def yahoo(symbol):
    """Daily closes from Yahoo via yfinance, as [(date, close)]."""
    import yfinance as yf
    df = yf.Ticker(symbol).history(period="6mo", interval="1d", auto_adjust=False)
    out = [(i.date(), float(c)) for i, c in df["Close"].dropna().items()]
    if symbol == "^TNX" and out and out[-1][1] > 20:  # old Yahoo quoted 10x yield
        out = [(d, c / 10) for d, c in out]
    return out


def cnbc(symbol):
    """Daily closes from CNBC's chart feed, with today's last quote appended."""
    r = requests.get("https://ts-api.cnbc.com/harmony/app/charts/1Y.json",
                     params={"symbol": symbol}, headers=UA, timeout=20)
    r.raise_for_status()
    bars = r.json()["barData"]["priceBars"]
    rows = {}
    for b in bars:
        ms = int(b.get("tradeTimeinMills") or b.get("tradeTimeInMills"))
        rows[dt.datetime.utcfromtimestamp(ms / 1000).date()] = float(b["close"])
    try:  # latest intraday quote, so the level is live rather than yesterday's bar
        q = requests.get(
            "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol",
            params={"symbols": symbol, "requestMethod": "itv", "noform": 1,
                    "partnerId": 2, "fund": 1, "exthrs": 1, "output": "json"},
            headers=UA, timeout=20).json()
        quote = q["FormattedQuoteResult"]["FormattedQuote"][0]
        last = float(str(quote["last"]).replace(",", "").rstrip("%"))
        stamp = quote.get("last_time", "")[:10]
        day = dt.date.fromisoformat(stamp) if stamp else dt.date.today()
        rows[day] = last
    except Exception as e:  # noqa: BLE001
        print(f"  cnbc quote {symbol}: {e}", file=sys.stderr)
    return sorted(rows.items())


def weekdays_only(hist):
    """Move weekend prints onto the Friday before, so 1D on a weekend shows
    Friday's move rather than ~0 against a duplicate Saturday quote."""
    rows = {}
    for d, c in hist:  # later rows win
        rows[d - dt.timedelta(days=max(0, d.weekday() - 4))] = c
    return sorted(rows.items())


def close_on_or_before(hist, day):
    vals = [c for d, c in hist if d <= day]
    return vals[-1] if vals else None


def close_before(hist, day):
    vals = [c for d, c in hist if d < day]
    return vals[-1] if vals else None


def change(kind, now, then):
    if then is None or now is None:
        return None
    return (now - then) * 100 if kind == "yield" else (now / then - 1) * 100


def main():
    today = dt.date.today()
    fomc = max(d for d in map(dt.date.fromisoformat, FOMC) if d <= today)
    if fomc == max(map(dt.date.fromisoformat, FOMC)):
        print("::warning::No future FOMC dates left in fetch.py; add the next year's schedule.")
    rows, errors = [], []
    for group, label, kind, dec, sources in INSTRUMENTS:
        hist, used = None, None
        for src, sym in sources:
            try:
                h = (yahoo if src == "yahoo" else cnbc)(sym)
                if label != "Bitcoin":
                    h = weekdays_only(h)
                if len(h) >= 2:
                    hist, used = h, f"{src}:{sym}"
                    break
                raise ValueError("no data")
            except Exception as e:  # noqa: BLE001
                errors.append(f"{label} {src}:{sym}: {e}")
                print(f"  {label} {src}:{sym} failed: {e}", file=sys.stderr)
        row = {"group": group, "name": label, "kind": kind, "dec": dec, "source": used}
        if hist:
            last_day, last = hist[-1]
            row.update({
                "last": last,
                "date": last_day.isoformat(),
                "d1": change(kind, last, hist[-2][1]),
                "w1": change(kind, last, close_on_or_before(hist, last_day - dt.timedelta(days=7))),
                "fomc": change(kind, last, close_before(hist, fomc)),
            })
        rows.append(row)
        print(f"{label:14} {used or 'FAILED'}")

    out = {
        "updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "fomc": fomc.isoformat(),
        "rows": rows,
        "errors": errors,
    }
    Path(__file__).with_name("docs").joinpath("data.json").write_text(json.dumps(out, indent=1))
    if all("last" not in r for r in rows):
        sys.exit("every source failed")


if __name__ == "__main__":
    main()
