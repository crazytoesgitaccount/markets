# Markets: a pocket price board

A phone web app showing the level, 1-day, 1-week and since-last-FOMC change for:
US/UK/JP/DE 2Y and 10Y yields, EURUSD, GBPUSD, USDJPY, USDMXN, USDCAD,
S&P 500, Nasdaq, TOPIX, Euro Stoxx 50, gold, WTI oil and bitcoin.

## How it works
- `fetch.py` pulls daily history from Yahoo Finance (via `yfinance`) and CNBC's quote feed,
  computes the changes, and writes `docs/data.json`.
- A GitHub Action (`.github/workflows/update.yml`) runs it every 15 minutes and commits the result.
- GitHub Pages serves `docs/`, which is the app. The app reloads prices every 2 minutes while open.

## Setup (about 5 minutes)
1. Create a new GitHub repo (it can be private if your plan has Pages for private repos; otherwise public)
   and push this folder to it.
2. Repo **Settings → Actions → General → Workflow permissions**: pick "Read and write permissions".
3. **Actions** tab → "Update prices" → **Run workflow** once. Check the log: each market prints its source, or FAILED.
4. **Settings → Pages**: Source "Deploy from a branch", branch `main`, folder `/docs`.
5. Open the Pages URL on your phone and choose **Add to Home Screen**
   (Safari: Share button; Chrome: ⋮ menu). It then opens full screen like an app.

## Changing things
- **Markets**: edit `INSTRUMENTS` in `fetch.py`. Each lists sources in order of preference.
- **FOMC dates**: add each new year's decision dates to `FOMC` in `fetch.py`.
- **"Since FOMC"** compares with the close on the day *before* the decision, so it includes the reaction.
- Yield changes are in basis points; everything else is in percent.

## Notes
- Yahoo and CNBC are free, unofficial feeds. They can change without warning or be delayed (~15 min for some markets).
  If a market shows "unavailable", the Action log says why.
- Scheduled Actions can run a few minutes late, and GitHub pauses them after 60 days with no repo activity
  (the bot's commits count as activity).
