"""Money-market data for the second tab: writes docs/mm.json.

Sources (official, no key needed):
  * NY Fed Markets API: SOFR, TGCR, EFFR, standing repo (SRF) and overnight reverse repo
    (ON RRP) operation results, and central bank liquidity swap operations.
  * US Treasury daily par yield curve: 1M, 3M, 6M bills (FRED as a fallback).
  * FRED (St. Louis Fed): IORB, for the rate-minus-IORB spreads.

Rates change in basis points; facility and swap-line usage change in dollars.
Each row carries its own value date, since sources publish at different times.
"""
import csv
import datetime as dt
import io
import json
import sys
from collections import defaultdict
from pathlib import Path

import requests

from fetch import FOMC, UA, close_before, close_on_or_before

NYFED = "https://markets.newyorkfed.org/api"
TODAY = dt.date.today()
START = TODAY - dt.timedelta(days=200)
SWAP_NAMES = {  # standing swap lines first, in this order
    "European Central Bank": "ECB",
    "Bank of Japan": "BoJ",
    "Bank of England": "BoE",
    "Swiss National Bank": "SNB",
    "Bank of Canada": "BoC",
}


def get(url, **params):
    r = requests.get(url, params=params, headers=UA, timeout=30)
    if not r.ok:  # include the server's explanation, so the Action log shows why
        raise ValueError(f"HTTP {r.status_code} for {r.url}: {r.text[:300]!r}")
    return r


def get_slow(url, **params):
    r = requests.get(url, params=params, headers=UA, timeout=20)
    if not r.ok:
        raise ValueError(f"HTTP {r.status_code} for {r.url}: {r.text[:300]!r}")
    return r


def day(s):
    return dt.date.fromisoformat(s[:10])


# ---------- reference rates ----------
def nyfed_rate(path):
    """[(date, {'rate', 'p25', 'p75'})]: the fixing and its 25th/75th percentiles, in %."""
    js = get(f"{NYFED}/rates/{path}/search.json",
             startDate=START.isoformat(), endDate=TODAY.isoformat()).json()
    num = lambda v: None if v in (None, "") else float(v)  # noqa: E731
    return sorted((day(r["effectiveDate"]), {"rate": float(r["percentRate"]),
                                             "p25": num(r.get("percentPercentile25")),
                                             "p75": num(r.get("percentPercentile75")),
                                             "top": num(r.get("targetRateTo"))})
                  for r in js["refRates"])


def fred_series(sid):
    text = get_slow("https://fred.stlouisfed.org/graph/fredgraph.csv", id=sid,
               cosd=(START - dt.timedelta(days=30)).isoformat()).text
    rows = list(csv.reader(io.StringIO(text)))[1:]
    return [(day(d), float(v)) for d, v in rows if v not in (".", "")]


IORB_CACHE = Path(__file__).with_name("docs").joinpath("iorb.json")


def fed_iorb_xml():
    """Daily IORB history (series RESBM_N.D) from the Fed Board's policy-rates download.
    The Fed plans to retire this download in 2027; fed_iorb_current() is the backup."""
    import xml.etree.ElementTree as ET
    import zipfile
    raw = get("https://www.federalreserve.gov/releases/prates/data/FRB_PRATES_xml.zip").content
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        root = ET.fromstring(z.read("PRATES_data.xml"))
    for series in root.iter():
        if series.tag.endswith("Series") and series.get("SERIES_NAME") == "RESBM_N.D":
            out = [(day(o.get("TIME_PERIOD")), float(o.get("OBS_VALUE")))
                   for o in series if o.tag.endswith("Obs") and o.get("OBS_VALUE") not in (None, "")]
            out = [(d, v) for d, v in out if d >= START - dt.timedelta(days=60)]
            if out:
                return out
    raise ValueError("IORB series RESBM_N.D not found in the Fed download")


def fed_iorb_current():
    """The current IORB and its effective date, from the file the Fed's IORB page reads."""
    js = get("https://www.federalreserve.gov/monetarypolicy/prates/PRATES.json").json()
    eff = dt.datetime.strptime(js["EffectiveDate"], "%m/%d/%Y").date()
    return [(eff, float(js["Value"]))]


def iorb_series(effr, errors):
    """(IORB by date, note). Tries the Fed's daily IORB download, then its current-rate file,
    then FRED; whatever works is merged into the saved history.
    If all fail: the saved history, carried forward (IORB only moves at FOMC meetings);
    with nothing saved: the top of the fed funds target range (from the NY Fed's EFFR data)
    less 10bp, which is how the Fed has set IORB since Dec 2024."""
    errs = []
    for label, fn in (("Fed download", fed_iorb_xml), ("Fed current rate", fed_iorb_current),
                      ("FRED", lambda: fred_series("IORB"))):
        try:
            hist = fn()
        except Exception as e:  # noqa: BLE001
            errs.append(f"IORB {label}: {e}")
            continue
        try:
            cached = {d.isoformat(): v for d, v in load_iorb_cache()}
        except Exception:  # noqa: BLE001
            cached = {}
        cached.update({d.isoformat(): v for d, v in hist})
        cutoff = (START - dt.timedelta(days=60)).isoformat()  # keep the saved file small
        cached = {k: v for k, v in sorted(cached.items()) if k >= cutoff}
        IORB_CACHE.write_text(json.dumps(cached))
        if errs:
            errors += errs
        return sorted((day(k), v) for k, v in cached.items()), None
    errors += errs
    print("  " + "\n  ".join(errs), file=sys.stderr)
    try:
        return load_iorb_cache(), None
    except Exception:  # noqa: BLE001
        pass
    derived = [(d, round(r["top"] - 0.10, 2)) for d, r in (effr or []) if r.get("top") is not None]
    if not derived:
        raise ValueError("no IORB source worked and EFFR has no target range")
    return derived, ("IORB is shown as the top of the fed funds target range less 10bp, "
                     "because the direct IORB sources could not be reached.")


def load_iorb_cache():
    data = json.loads(IORB_CACHE.read_text())
    if not data:
        raise ValueError("no saved IORB history")
    return sorted((day(k), v) for k, v in data.items())


def less_iorb(hist, iorb, field):
    """Spread of one field of a rate series over IORB on the same date, in bp."""
    out = []
    for d, rec in hist:
        i = close_on_or_before(iorb, d)
        if rec.get(field) is not None and i is not None:
            out.append((d, round((rec[field] - i) * 100, 2)))
    return out


# ---------- T-bills ----------
def treasury_bills():
    """{'1M': [(date, yield)], '3M': [...], '6M': [...]} from Treasury's par yield curve CSV."""
    want = {"1M": ("1 mo",), "3M": ("3 mo",), "6M": ("6 mo",)}
    out = defaultdict(dict)
    for year in sorted({START.year, TODAY.year}):
        text = get("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
                   f"daily-treasury-rates.csv/{year}/all",
                   type="daily_treasury_yield_curve", field_tdr_date_value=year,
                   page="", _format="csv").text
        for row in csv.DictReader(io.StringIO(text.lstrip("﻿"))):
            cols = {k.strip().lower(): v for k, v in row.items() if k}
            d = dt.datetime.strptime(cols["date"], "%m/%d/%Y").date()
            for key, names in want.items():
                v = next((cols[n] for n in names if cols.get(n)), None)
                if v not in (None, "", "N/A"):
                    out[key][d] = float(v)
    if not all(out[k] for k in want):
        raise ValueError(f"missing columns: {[k for k in want if not out[k]]}")
    return {k: sorted(v.items()) for k, v in out.items()}


def fred_bills():
    return {key: fred_series(sid) for key, sid in (("1M", "DGS1MO"), ("3M", "DGS3MO"), ("6M", "DGS6MO"))}


# ---------- repo / reverse repo ----------
def nyfed_ops(kind):
    """Daily total accepted ($bn) for 'repo' (standing repo) or 'reverserepo' (ON RRP).
    SRF runs a morning and an afternoon operation, so amounts are summed per day.
    Tries several forms of the NY Fed repo API, as the date-range search was refused."""
    op_type = "Repo" if kind == "repo" else "Reverse Repo"
    attempts = [
        (f"{NYFED}/rp/{kind}/all/results/last/300.json", {}),
        (f"{NYFED}/rp/results/search.json",
         {"startDate": START.isoformat(), "endDate": TODAY.isoformat(), "operationTypes": op_type}),
        (f"{NYFED}/rp/{kind}/all/results/search.json",
         {"startDate": (TODAY - dt.timedelta(days=90)).isoformat(), "endDate": TODAY.isoformat()}),
    ]
    errs = []
    for url, params in attempts:
        try:
            js = get(url, **params).json()
            break
        except Exception as e:  # noqa: BLE001
            errs.append(str(e))
    else:
        raise ValueError(" | ".join(errs))
    body = next(v for v in js.values() if isinstance(v, dict) and "operations" in v)
    total = defaultdict(float)
    for op in body["operations"]:
        if op.get("operationType", op_type) != op_type or op.get("totalAmtAccepted") is None:
            continue  # other operation types, or announced but not yet run
        total[day(op["operationDate"])] += float(op["totalAmtAccepted"]) / 1e9
    if not total:
        raise ValueError("no operations in response")
    return sorted(total.items())


# ---------- swap lines ----------
def swap_outstanding():
    """Outstanding US-dollar swap-line usage by counterparty ($m), per business day.
    An operation counts from its settlement date until the day before maturity."""
    js = get(f"{NYFED}/fxs/usdollar/search.json",
             startDate=(START - dt.timedelta(days=100)).isoformat(),
             endDate=TODAY.isoformat(), dateType="trade").json()
    ops = js["fxSwaps"]["operations"]
    names = list(SWAP_NAMES.values())
    for op in ops:
        n = SWAP_NAMES.get(op["counterparty"], op["counterparty"])
        if n not in names:
            names.append(n)
    days, d = [], START
    while d <= TODAY:
        if d.weekday() < 5:
            days.append(d)
        d += dt.timedelta(days=1)
    series = {n: [] for n in names}
    for d in days:
        live = defaultdict(float)
        for op in ops:
            if day(op["settlementDate"]) <= d < day(op["maturityDate"]):
                live[SWAP_NAMES.get(op["counterparty"], op["counterparty"])] += float(op["amount"]) / 1e6
        for n in names:
            series[n].append((d, live[n]))
    return series


# ---------- assemble ----------
def chg(kind, now, then):
    if now is None or then is None:
        return None
    return (now - then) * 100 if kind == "yield" else now - then


def row(group, name, kind, dec, hist, fomc, fomc_same_day=False):
    r = {"group": group, "name": name, "kind": kind, "dec": dec}
    if not hist:
        return r
    last_day, last = hist[-1]
    if kind == "amount" and dec == 1:  # $bn facilities: more decimals when usage is small
        r["dec"] = 3 if abs(last) < 1 else 2 if abs(last) < 100 else 1
    # Overnight rates for the decision day were set before the 2pm announcement,
    # so for them the baseline is the decision day's own fixing.
    base = (close_on_or_before(hist, fomc) if fomc_same_day else close_before(hist, fomc))
    r.update(last=last, date=last_day.isoformat(),
             d1=chg(kind, last, hist[-2][1]) if len(hist) > 1 else None,
             w1=chg(kind, last, close_on_or_before(hist, last_day - dt.timedelta(days=7))),
             fomc=chg(kind, last, base))
    return r


def main():
    fomc = max(d for d in map(dt.date.fromisoformat, FOMC) if d <= TODAY)
    rows, errors = [], []

    def attempt(label, fn, *a):
        try:
            return fn(*a)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{label}: {e}")
            print(f"  {label} failed: {e}", file=sys.stderr)
            return None

    rates = {name: attempt(name, nyfed_rate, path) for name, path in
             (("SOFR", "secured/sofr"), ("TGCR", "secured/tgcr"), ("EFFR", "unsecured/effr"))}
    for name, hist in rates.items():
        rows.append(row("Overnight rates", name, "yield", 2,
                        hist and [(d, r["rate"]) for d, r in hist], fomc, True))
    iorb_note = None
    try:
        iorb, iorb_note = iorb_series(rates.get("EFFR"), errors)
    except Exception as e:  # noqa: BLE001
        iorb = None
        errors.append(f"IORB: {e}")
    for g, field in (("Spread to IORB", "rate"), ("25th percentile less IORB", "p25"),
                     ("75th percentile less IORB", "p75")):
        for name, hist in rates.items():
            rows.append(row(g, name, "amount", 0,
                            hist and iorb and less_iorb(hist, iorb, field) or None, fomc, True))

    bills = attempt("T-bills (Treasury)", treasury_bills) or attempt("T-bills (FRED)", fred_bills) or {}
    for k in ("1M", "3M", "6M"):
        rows.append(row("T-bills", f"{k} bill", "yield", 2, bills.get(k), fomc))

    g = "Fed facilities"
    rows.append(row(g, "Standing repo", "amount", 1, attempt("Standing repo", nyfed_ops, "repo"), fomc))
    rows.append(row(g, "Reverse repo", "amount", 1, attempt("ON RRP", nyfed_ops, "reverserepo"), fomc))

    swaps = attempt("Swap lines", swap_outstanding)
    g = "Swap lines outstanding"
    if swaps:
        total = [(d, sum(v[i][1] for v in swaps.values())) for i, (d, _) in enumerate(next(iter(swaps.values())))]
        for n, hist in swaps.items():
            rows.append(row(g, n, "amount", 0, hist, fomc))
        rows.append(row(g, "Total", "amount", 0, total, fomc))
    else:
        rows += [row(g, n, "amount", 0, None, fomc) for n in SWAP_NAMES.values()]

    for r in rows:
        print(f"{r['name']:16} {r.get('date', 'FAILED')} {r.get('last')}")
    out = {"updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
           "fomc": fomc.isoformat(), "rows": rows, "errors": errors,
           "note": iorb_note}
    Path(__file__).with_name("docs").joinpath("mm.json").write_text(json.dumps(out, indent=1))
    if all("last" not in r for r in rows):
        sys.exit("every source failed")


if __name__ == "__main__":
    main()
