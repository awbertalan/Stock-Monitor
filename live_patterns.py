"""
Live candlestick-pattern paper-trading engine — v1, launched 2026-05-25.

Mirrors live_signals.py's mean-reversion engine but uses candlestick patterns
as the entry trigger. Separate paper wallet, separate log, separate state file
to enable apples-to-apples A/B comparison with the mean-reversion engine.

Strategy
  Entry triggers: bullish candlestick patterns firing on yesterday's completed
                  daily OHLC bar
                    Bullish Engulfing | Morning Star | Piercing Line
                    Three White Soldiers | Tweezer Bottom
                    Hammer — DETECTED BUT ENTRY-DISABLED since 2026-08-18
                    (see ENTRY_DISABLED_PATTERNS)
  Filters:        not Friday entry · not after 16:30 local · ret_20d > -15%
                  · stem-dedup vs existing positions · SL cooldown 1d (same-day block) ·
                  TP/TIMEOUT same-day block
                  · yesterday's candle must be the previous session's, read
                    from a price file written after that session had fully
                    printed (pat-6 — see BAR_SETTLE_MIN / MAX_STALE_SHARE)
                  · no earnings report or dividend ex-date from the entry day
                    through the exit-by date (pat-7 — see event_during_hold)
  Exits:          TP +2.0%, SL -2.0%, max 7-day hold (limit-fill capped via
                  apply_exit_checks reused from live_signals)
  Sizing:         single tier — target 70k, cap 85k, floor 35k against 500k SEK
  Universe:       OMX large cap (loaded from stock_names.csv)

OHLC source
  We aggregate the existing intraday *_7d.csv files (1-min closes) into daily
  OHLC bars. Gives us 5-7 daily bars per stock right now. Once the EOD OHLC
  capture under ohlc/ accumulates ~30+ days (early July 2026), the engine can
  be migrated to read from ohlc/{insref}_OHLC.csv for more accurate bars
  (the intraday file only has minute closes, not actual highs/lows of each
  minute, so the derived high/low is "max/min of minute closes" — close enough
  but not exact).

Run lifecycle
  Called from live_signals.main() after the mean-reversion run completes,
  inside the same 3-min LaunchAgent cadence. We use the same load_state/
  save_state/apply_exit_checks helpers as live_signals so cooldown, limit-fill
  capping, conviction sizing all behave identically.
"""

import csv
import glob
import os
import sys
from datetime import datetime, timedelta, timezone
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))

import env_loader                                    # noqa: E402
env_loader.load_env()
import engine_common as ec                           # noqa: E402
import live_signals as L                             # reuse helpers          # noqa: E402
import calendar_cache                                # noqa: E402
import version as V                                  # noqa: E402
import notify                                        # noqa: E402

ROOT       = os.path.dirname(os.path.abspath(__file__))
STATE_DIR  = os.path.join(ROOT, "state")
LOGS_DIR   = os.path.join(ROOT, "logs")
BASE       = os.path.join(ROOT, "Instrumenttype", "Equity", "SEK")
STATE_PATH      = os.path.join(STATE_DIR, "live_patterns_portfolio.json")
LOG_PATH        = os.path.join(LOGS_DIR,  "live_patterns.log")
FORCE_SELL_PATH = os.path.join(STATE_DIR, "live_patterns_force_sell.json")

WALLET_START  = 500_000.0
POS_MIN       =  35_000.0
TARGET_SIZE   =  70_000.0
CAP_SIZE      =  85_000.0

TP_PCT        =  0.020
SL_PCT        = -0.020   # -2.0% (matched to live_signals on 2026-05-25)
MAX_HOLD_DAYS = 7
COOLDOWN_DAYS = 1   # SL-exit re-entry block (reduced from 7 → 1 on 2026-06-13: same-day block only, next trading day allowed)
CRASH_GUARD   = -0.15
LATE_ENTRY_CUTOFF_MIN = 16 * 60 + 30   # 16:30 — no new entries after this

# Confluence gate (added 2026-06-13). When True, only enter if >= 2 distinct
# bullish patterns fire on the same bar. Bullish Engulfing was the only
# positively-validated pattern in the first 30 trades (+1,821 SEK n=8) while
# Hammer/Morning Star ran net-negative — confluence biases entries toward
# the higher-conviction setups. Flip to False to restore solo-pattern entries.
CONFLUENCE_REQUIRED   = True
CONFLUENCE_MIN_COUNT  = 2

# Patterns that still get DETECTED (so we keep collecting evidence on them) but
# may no longer open a position, and no longer count toward the confluence
# threshold above. Hammer was retired 2026-08-18 at n=9 / 22.2% WR / -6,637 SEK
# — a bigger loss than the whole wallet's drawdown — after the 2026-06-13 parity
# fixes failed to move it. Removing a name here re-enables it immediately.
ENTRY_DISABLED_PATTERNS = frozenset({"Hammer"})

# Block a name already held in the Signals or Cross wallet, collapsed to the
# company stem. This engine bought Electrolux A on 2026-08-24 while Signals held
# Electrolux B — 140k of one company across two books. Trade-off (the wallets
# stop being independent strategy samples) documented in engine_common.
CROSS_WALLET_DEDUPE = True

# "Yesterday's candle" has to be yesterday's, and finished (pat-6, 2026-11-15).
#
# The detectors run on the newest daily bar dated before today, built from the
# minute prints in each stock's *_7d.csv. Only app.py's sweep writes those
# files, and nothing used to check what was in them:
#   · Old. If the sweep stops (app.py not running, the Mac asleep, a name that
#     is no longer refreshed) the newest bar is days old, yet it was read as
#     "yesterday" and the same pattern fired again every morning.
#   · Half-finished. The sweep runs every 15 minutes during market hours and
#     far less often after them (every 4 hours with the current settings), and
#     not at all while the Mac sleeps. A file last written at 16:50 holds the
#     session up to ~16:35 (the feed is 15 minutes behind), so the next
#     morning's "yesterday" candle was missing the last hour and the closing
#     auction: a different candle from the real one.
# A name is now scanned only when its file was written after the previous
# session had fully printed AND its newest completed bar is that session's.
#
# BAR_SETTLE_MIN: minutes after the close (13:00 on a half-day) by which the
# delayed feed has published every print of the session, the closing auction
# included. That print reaches us at ~17:46; live_signals waits on the same lag.
BAR_SETTLE_MIN  = 20
# More than this share of the scanned names behind means the price files as a
# whole are not being refreshed. Entries are then held for the run, with the
# reason persisted for /live-patterns and read by live_cross. Buying only the
# few names that happen to be current (opening a stock page refreshes that one
# file) would be a selection nobody chose. Same threshold and meaning as
# live_breakout.MAX_STALE_SHARE.
MAX_STALE_SHARE = 0.25
# The write time proves when a file was fetched, not what the fetch returned
# (review of 2026-11-16): if the feed was further behind than usual, or frozen,
# a file written after the settle time can still hold a session that stops
# early. A finished session has a print in its last BAR_TAIL_MIN minutes
# for nearly every large cap (153 of 158 on 2026-11-13; the rest are thin
# names, which is why this is judged over the scan and never per name). When
# fewer than MIN_COMPLETE_SHARE of the scanned names have one, the candles
# are not trusted and entries are held, like MAX_STALE_SHARE.
BAR_TAIL_MIN       = 10
MIN_COMPLETE_SHARE = 0.50

# Log retention (same in-place truncation trick as live_signals)
LOG_RETAIN_HOURS     = 24
LOG_ROTATE_MIN_BYTES = 200_000


# ── State persistence ────────────────────────────────────────────────────────

def load_state():
    return ec.load_state(STATE_PATH, {
        "cash":          WALLET_START,
        "wallet_start":  WALLET_START,
        "positions":     {},
        "closed_trades": [],
        "last_run":      None,
    })


def save_state(state):
    ec.save_state(STATE_PATH, state, in_session=L.is_market_open())


def rotate_log():
    """Trim live_patterns.log to the last 24h — see engine_common.rotate_log."""
    ec.rotate_log(LOG_PATH, " Live patterns run @ ", LOG_RETAIN_HOURS, LOG_ROTATE_MIN_BYTES)


# ── OHLC aggregation from intraday files ─────────────────────────────────────

def load_intraday(folder):
    """(rows, fetched_at) for the *_7d.csv inside `folder`.

    rows        sorted [(ts_ms, price), …], one minute close per row
    fetched_at  local time the file was last written. webScrapper.update_csvs
                rewrites it on every successful fetch and leaves it alone when
                a fetch parsed nothing, so this is when the prints in it were
                last pulled from the feed. Read off the open handle, so it
                describes the bytes actually read even if the sweep swaps the
                file in mid-scan.

    ([], None) when the folder has no such file or it cannot be read."""
    candidates = glob.glob(os.path.join(folder, "*_7d.csv"))
    if not candidates:
        return [], None
    rows = []
    try:
        with open(candidates[0], encoding="utf-8") as f:
            fetched_at = datetime.fromtimestamp(os.fstat(f.fileno()).st_mtime)
            for r in csv.reader(f):
                try:
                    rows.append((int(float(r[0])), float(r[1])))
                except (ValueError, IndexError):
                    pass
    except (OSError, csv.Error, UnicodeDecodeError):
        return [], None
    rows.sort()
    return rows, fetched_at


def load_intraday_minute_closes(folder):
    """Find the *_7d.csv inside `folder` and return sorted [(ts_ms, price), …]."""
    return load_intraday(folder)[0]


def aggregate_to_daily_ohlc(minute_rows):
    """Group 1-min closes into daily OHLC bars (UTC date buckets)."""
    by_day = defaultdict(list)
    for ts, p in minute_rows:
        d = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).date()
        by_day[d].append(p)
    bars = []
    for d in sorted(by_day.keys()):
        prices = by_day[d]
        bars.append({
            "date":  d,
            "open":  prices[0],
            "high":  max(prices),
            "low":   min(prices),
            "close": prices[-1],
        })
    return bars


# ── Is "yesterday's candle" really yesterday's, and finished? ────────────────

def previous_session(today):
    """The last trading day before `today`."""
    d = today - timedelta(days=1)
    while not L.is_trading_day(d):
        d -= timedelta(days=1)
    return d


def bar_settle_time(session):
    """Local time from which a fetch holds every print of `session`: its close
    (13:00 on a half-day) plus the feed lag."""
    close_h, close_m = L.market_close_for(session)
    return (datetime(session.year, session.month, session.day, close_h, close_m)
            + timedelta(minutes=BAR_SETTLE_MIN))


def completed_bar_index(bars, today):
    """Index of the newest bar dated before `today` (today's own bar is still
    forming during market hours), or -1 when there is none."""
    idx = len(bars) - 1
    while idx >= 0 and bars[idx]["date"] >= today:
        idx -= 1
    return idx


def last_print_minute(minute_rows, session):
    """Local minute of the day of the newest print dated `session` (UTC date
    bucket, as in aggregate_to_daily_ohlc), or None when there is none.
    `minute_rows` is sorted oldest first."""
    for ts, _price in reversed(minute_rows):
        d = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).date()
        if d == session:
            local = datetime.fromtimestamp(ts / 1000)
            return local.hour * 60 + local.minute
        if d < session:
            break
    return None


def yesterday_bar_problem(bars, fetched_at, today):
    """(problem, behind) for the bar the detectors read as yesterday's candle.

    problem  None when the price file was written after the previous session
             had fully printed and its newest completed bar is that session's;
             otherwise a ready-to-show phrase saying which test failed.
    behind   True when the fault is the price FILE: app.py's sweep has not
             rewritten it since the previous session ended, so the bar is old
             or half-finished. False when the file is current and the stock
             simply did not trade that day. Only `behind` names count toward
             MAX_STALE_SHARE.
    """
    want = previous_session(today)
    if fetched_at is None or fetched_at < bar_settle_time(want):
        when = fetched_at.strftime("%Y-%m-%d %H:%M") if fetched_at else "never"
        return (f"price file last refreshed {when}, before the "
                f"{want.isoformat()} session had fully printed"), True
    idx = completed_bar_index(bars, today)
    if idx < 0 or bars[idx]["date"] != want:
        newest = bars[idx]["date"].isoformat() if idx >= 0 else "none"
        return (f"no trades on {want.isoformat()} "
                f"(newest completed bar {newest})"), False
    return None, False


# ── Pattern detectors (ported from the 2026-05-23 smoketest) ─────────────────

def _is_bull(b): return b["close"] > b["open"]
def _is_bear(b): return b["close"] < b["open"]
def _body(b):    return abs(b["close"] - b["open"])
def _range(b):   return max(b["high"] - b["low"], 1e-9)
def _upper(b):   return b["high"] - max(b["open"], b["close"])
def _lower(b):   return min(b["open"], b["close"]) - b["low"]


def _downtrend_before(bars, idx, prior_daily_closes):
    """Was the trend declining heading into bars[idx]?

    bars                  — list of dicts with at least 'date' + 'close'
    idx                   — index in `bars` we're checking
    prior_daily_closes    — {date: close} from the daily *_History.csv for the
                            wider trend context (older than what's in `bars`)
    """
    closes = [bars[j]["close"] for j in range(idx - 1, max(idx - 6, -1), -1)]
    need = 5 - len(closes)
    if need > 0 and prior_daily_closes:
        first_bar_date = bars[max(idx - len(closes) - 1, 0)]["date"]
        prior_dates = sorted(d for d in prior_daily_closes if d < first_bar_date)
        # Newest first, like the rest of `closes`, so closes[-1] really is the
        # oldest. Appending in date order (pat-5 and earlier) left the most
        # recent of the borrowed closes in that slot whenever two or more were
        # needed (a holiday week, a day without a print), and the 1.5%
        # downtrend test then ran over a shorter window than intended.
        for d in reversed(prior_dates[-need:]):
            closes.append(prior_daily_closes[d])
    if len(closes) < 3 or closes[0] >= closes[-1]:
        return False
    # Magnitude floor: closes[0] is the most-recent bar, closes[-1] the oldest;
    # a real downtrend needs the recent close at least 1.5% below the older one,
    # not just any tick-level drift.
    return (closes[0] - closes[-1]) / closes[-1] <= -0.015


def pat_hammer(bars, i, prior):
    if i < 1: return False
    b = bars[i]
    if not _is_bull(b): return False
    if _body(b) < 0.001 * b["close"]: return False   # kill doji degeneracy (body=0 trivially passes _lower>=2*body)
    if _body(b) > 0.3 * _range(b): return False
    if _lower(b) < 2 * _body(b):  return False
    if _upper(b) > 0.5 * _body(b): return False
    return _downtrend_before(bars, i, prior)


def pat_engulfing(bars, i, prior):
    if i < 1: return False
    prev, curr = bars[i - 1], bars[i]
    if not (_is_bear(prev) and _is_bull(curr)): return False
    if not (curr["open"] <= prev["close"] and curr["close"] >= prev["open"]):
        return False
    return _downtrend_before(bars, i, prior)


def pat_morning_star(bars, i, prior):
    if i < 2: return False
    d1, d2, d3 = bars[i - 2], bars[i - 1], bars[i]
    if not _is_bear(d1) or _body(d1) < 0.4 * _range(d1): return False
    if _body(d2) > 0.3 * _range(d2): return False
    if not _is_bull(d3): return False
    mid_d1 = (d1["open"] + d1["close"]) / 2
    if d3["close"] < mid_d1: return False
    return _downtrend_before(bars, i, prior)


def pat_piercing(bars, i, prior):
    if i < 1: return False
    prev, curr = bars[i - 1], bars[i]
    if not (_is_bear(prev) and _is_bull(curr)): return False
    if _body(prev) < 0.4 * _range(prev): return False
    if curr["open"] >= prev["close"]: return False
    mid_prev = (prev["open"] + prev["close"]) / 2
    if curr["close"] <= mid_prev:     return False
    if curr["close"] >= prev["open"]: return False  # else it's engulfing
    return _downtrend_before(bars, i, prior)


def pat_three_white(bars, i, prior):
    if i < 2: return False
    d1, d2, d3 = bars[i - 2], bars[i - 1], bars[i]
    for d in (d1, d2, d3):
        if not _is_bull(d):              return False
        if _body(d) < 0.6 * _range(d):   return False
        if _upper(d) > 0.3 * _body(d):   return False
    return (d2["close"] > d1["close"] and d3["close"] > d2["close"]
        and d2["open"]  > d1["open"]  and d3["open"]  > d2["open"])


def pat_tweezer_bottom(bars, i, prior):
    if i < 1: return False
    prev, curr = bars[i - 1], bars[i]
    tol = max(prev["low"], curr["low"]) * 0.003
    if abs(prev["low"] - curr["low"]) > tol: return False
    if not _is_bull(curr): return False
    return _downtrend_before(bars, i, prior)


PATTERNS = [
    ("Hammer",               pat_hammer),
    ("Bullish Engulfing",    pat_engulfing),
    ("Morning Star",         pat_morning_star),
    ("Piercing Line",        pat_piercing),
    ("Three White Soldiers", pat_three_white),
    ("Tweezer Bottom",       pat_tweezer_bottom),
]


def detect_patterns_on_yesterday(bars, daily_closes, errors=None, ticker=None,
                                 today=None):
    """Run all 6 patterns on the LATEST COMPLETED bar.

    "Latest completed" = the newest bar dated before `today` (today's bar is
    still forming during market hours). Returns a list of pattern names that
    triggered. Empty list if no pattern fires or if there aren't enough bars.

    Whether that bar really is yesterday's, and finished, is not judged here:
    the scan asks yesterday_bar_problem() first and only calls this for a
    name that passed.

    A detector that raises is still skipped for this stock — one malformed bar
    must not abort the whole scan — but the exception is no longer thrown away.
    Pass `errors` (a list) and the raise is recorded as
    {ticker, pattern, error} for the caller to log and persist. It used to be
    `except Exception: pass`, which made a broken detector look exactly like a
    quiet market: the name just stopped appearing in `hits`, on every stock, on
    every 3-min tick, with nothing in the log. That matters doubly now that
    live_cross counts these fires for its own confluence gate — one dead
    detector can stall entries in two wallets at once."""
    if not bars:
        return []
    if today is None:
        today = ec.today_local()
    # Pick the last completed bar — drop today's in-progress bar if present
    idx = completed_bar_index(bars, today)
    if idx < 1:
        return []
    hits = []
    for name, fn in PATTERNS:
        try:
            if fn(bars, idx, daily_closes):
                hits.append(name)
        except Exception as e:
            if errors is not None:
                errors.append({"ticker": ticker, "pattern": name, "error": repr(e)})
    return hits


# ── Universe + filters ───────────────────────────────────────────────────────

def is_friday_today():
    return ec.is_friday()


def past_late_entry_cutoff():
    return ec.past_cutoff(LATE_ENTRY_CUTOFF_MIN)


def event_during_hold(insref, today, events_cache):
    """(blocked, reason): does an earnings report or a dividend ex-date fall
    inside the holding period of a position bought today, from today through
    its exit-by date (today + MAX_HOLD_DAYS sessions, the date the position
    itself is given)?

    pat-7 (2026-11-19). Until then this engine used the shared +-7-calendar-
    day window (calendar_cache.has_nearby_event), which blocks a fire that
    comes AFTER an event as well as one before it, and lets through an event
    8-11 days out that still falls inside a 7-session hold. Replaying this
    engine's own detectors on candles rebuilt from the minute archive
    (entries 2026-05-22..11-19, 2+ gate, live exits, every fire at 70k):
      · +-7 days (pat-6):         n=117, +0.11% gross / +0.03% net a trade
      · during the hold (pat-7):  n=121, +0.30% gross / +0.21% net a trade,
                                  +0.27% / +0.32% gross in the two halves
    The 12 post-event fires this lets in averaged +1.38% (10 of 12 won); the
    8 later in-hold events it now blocks averaged -0.74%. Eligible fires
    outside any event window earned nothing (-0.03%, n=650). Holding through
    a report risks an opening gap, and the ex-dividend drop (prices here are
    not dividend-adjusted) reads as a loss and can trip the stop; buying
    after either carries neither risk. Live Signals and Live Cross keep the
    +-7-day window."""
    return calendar_cache.has_event_between(
        insref, today, L.add_trading_days(today, MAX_HOLD_DAYS), cache=events_cache)


# ── Main run ─────────────────────────────────────────────────────────────────

def main():
    rotate_log()
    log = open(LOG_PATH, "a", encoding="utf-8")

    def out(msg=""):
        log.write(msg + "\n")
        log.flush()

    state = load_state()
    now_local_ts = datetime.now().replace(microsecond=0).isoformat()
    today = ec.today_local()   # local Stockholm trade date (feed is market-local)

    out("=" * 72)
    out(f" Live patterns run @ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} local")
    out("=" * 72)

    if not L.is_market_open():
        out(" Market closed (Stockholm OMX 09:00-17:30 Mon-Fri). Skipping.")
        log.close()
        return

    # ── 1. Universe + live quotes ────────────────────────────────────────────
    primary, _ = L.build_universe()
    live = L.fetch_live_parallel(primary)

    # Ensure open-position tickers have live quotes too (for exit checks)
    for tk in state["positions"]:
        if tk in live:
            continue
        insref = state["positions"][tk].get("insref")
        if insref:
            q = L.get_live(insref)
            if q.get("ok"):
                live[tk] = q
            else:
                # Tag as 'stale' so apply_exit_checks won't trigger TP/SL
                # against the entry-price placeholder.
                live[tk] = {"last": state["positions"][tk]["entry_price"],
                            "ok": True, "source": "stale"}

    # A `lastprice` of 0 — halted name, no print yet, or a bad tick — reaches us
    # as a perfectly ok-looking quote: get_live() only rejects payloads carrying
    # an 'error' key. The entry path below already refuses those, but
    # apply_exit_checks only skips on `last is None`, so a zero sails past
    # `0 >= tp` and satisfies `0 <= sl` — booking a phantom stop-loss at the
    # stop price against a position that never moved, plus a cooldown that then
    # blocks re-entry. Tag such quotes 'stale' instead: that is the flag
    # apply_exit_checks and build_quote_snapshot already honour, so the position
    # is left alone this run and the UI keeps showing its last known-good price.
    bad_quotes = []
    for tk, q in live.items():
        last = q.get("last")
        if last is None or q.get("source") == "stale":
            continue
        if not isinstance(last, (int, float)) or last <= 0:
            bad_quotes.append(f"{tk}={last!r}")
            q["source"] = "stale"
    if bad_quotes:
        out(f" Non-positive live quote(s) ignored this run ({len(bad_quotes)}): "
            + ", ".join(bad_quotes[:10])
            + (f"  ... +{len(bad_quotes) - 10} more" if len(bad_quotes) > 10 else ""))

    # ── 2. Apply exit checks (reuses live_signals' limit-fill logic).
    # Honour user-queued manual sells from live_patterns_force_sell.json.
    force_sells = L.load_force_sells(FORCE_SELL_PATH)
    closed_now  = L.apply_exit_checks(state, today, now_local_ts, live, force_sells,
                                      engine="patterns")
    # Wallet first, queue second, as live_signals does since 0.23.0. The rest of
    # this run takes a while before its final save; if anything in it raised,
    # the sells booked just now were lost while the "Sell now" requests they
    # answered had already left the queue, and the atexit push still announced
    # them. Saving here makes a booked sell permanent before anything else runs.
    if closed_now:
        save_state(state)
    # reconcile, not consume: a request whose position is already gone (sold
    # at TP/SL moments before) is dropped and named, instead of staying armed
    # to market-sell the next position opened in that name.
    L.reconcile_force_sells(state, closed_now, force_sells,
                            path=FORCE_SELL_PATH, engine="patterns")
    if closed_now:
        out(f"\n--- CLOSED THIS RUN ({len(closed_now)}) ---")
        for t in closed_now:
            out(f"  [PAT]     {t['ticker']:<22} {t['reason']:<7} @ {t['exit_price']:.2f}   "
                f"P&L {t['pnl_sek']:+,.0f} SEK ({t['ret_pct']*100:+.2f}%)   "
                f"opened {t['entry_date']}  pattern={(t.get('signal_info') or {}).get('pattern','?')}")

    # ── 3. Skip new-entry stage if we're past the late-entry cutoff or Friday ──
    if is_friday_today():
        out(" No entries on Friday (weekend-risk rule).")
        _report_open(state, live, out)
        _persist_ui_snapshot(state, live,
                             entry_gate="no entries on Friday (weekend-risk rule)",
                             ts=now_local_ts)
        save_state(state)
        log.close()
        return
    if past_late_entry_cutoff():
        out(f" Past 16:30 cutoff ({datetime.now().strftime('%H:%M')}) — no new entries.")
        _report_open(state, live, out)
        _persist_ui_snapshot(
            state, live,
            entry_gate=f"past the 16:30 late-entry cutoff ({datetime.now().strftime('%H:%M')})",
            ts=now_local_ts)
        save_state(state)
        log.close()
        return

    # ── 4. Build cooldown lookup (same rules as live_signals) ────────────────
    recent_exits = ec.build_recent_exits(state)

    held_stems = {L.company_stem(tk) for tk in state["positions"]}
    foreign_stems = (ec.foreign_held_stems(ec.sibling_wallets("patterns"), L.company_stem)
                     if CROSS_WALLET_DEDUPE else {})

    # ── 5. Pattern scan: for each tradable, detect on latest completed bar ───
    pattern_fires = []
    # Scan-stage rejections (unreadable/short history, crash guard) are kept
    # OUT of new_skipped: that list is persisted as state["last_skipped"] and
    # the page's "Blocked this run" panel describes it as "pattern fires the
    # engine refused" — these names never fired anything. In a market-wide
    # drawdown the crash guard alone can reject most of the universe, which
    # would bury the genuine entry-stage blocks (confluence, cooldown, stem
    # dedup, liquidity) in an unpaginated panel and push them out of the
    # first-10 log block. Logged below under their own heading instead.
    scan_skipped = []
    det_errors = []
    # Price-file health for this scan — see BAR_SETTLE_MIN / MAX_STALE_SHARE.
    want_session = previous_session(today)
    bar_checked  = 0
    bar_behind   = []      # file not rewritten since want_session fully printed
    bar_no_print = []      # file current, the stock did not trade that session
    newest_fetch = None
    # Content test: how many scanned names have a print from the last
    # BAR_TAIL_MIN minutes of that session — see MIN_COMPLETE_SHARE.
    close_h, close_m = L.market_close_for(want_session)
    tail_from    = close_h * 60 + close_m - BAR_TAIL_MIN
    bar_ok       = 0       # passed the per-name test
    bar_complete = 0       # ... and has a print in the session's last minutes
    newest_print = None
    for t in primary:
        name = t["name"]
        # A name this wallet already holds is scanned like any other (x-6). It
        # used to be skipped right here, before detection, and the list
        # published to live_cross is rebuilt from every scan, so a name
        # Patterns bought in the morning had vanished from that list by the
        # close, the only moment Cross can act. Cross needs a 2+-pattern fire,
        # which is exactly what Patterns buys, so it could only ever see names
        # Patterns had refused or already sold. The fire is tagged `held` and
        # dropped at the entry stage instead.
        held = name in state["positions"]
        # Bugfix 2026-05-25: build_universe() stores `folder` as the bare
        # basename (e.g. "104_HexagonB"), not a full path. Prepend BASE so
        # the *_7d.csv glob actually resolves. Before this fix the engine
        # silently returned 0 bars for every stock and produced 0 entries.
        minute_rows, fetched_at = load_intraday(os.path.join(L.BASE, t["folder"]))
        bars = aggregate_to_daily_ohlc(minute_rows)
        if len(bars) < 2:
            continue
        bar_checked += 1
        if newest_fetch is None or fetched_at > newest_fetch:
            newest_fetch = fetched_at
        problem, behind = yesterday_bar_problem(bars, fetched_at, today)
        if problem:
            (bar_behind if behind else bar_no_print).append(name)
            scan_skipped.append({"ticker": name, "reason": problem})
            continue
        bar_ok += 1
        last_min = last_print_minute(minute_rows, want_session)
        if last_min is not None:
            if last_min >= tail_from:
                bar_complete += 1
            if newest_print is None or last_min > newest_print:
                newest_print = last_min
        # Daily-history closes for the wider trend context
        daily_closes = {}
        try:
            for ts, p in L.load_history_closes(t["csv"]):
                daily_closes[datetime.fromtimestamp(ts / 1000, tz=timezone.utc).date()] = p
        except (OSError, csv.Error, UnicodeDecodeError) as e:
            # Was `except OSError: pass`, which left daily_closes empty and let
            # the run continue — and an empty dict does not fail the crash guard
            # below, it skips it. Missing history silently *loosened* the one
            # gate that refuses a falling knife (and simultaneously starved
            # _downtrend_before of its wider context). A history we cannot read
            # disqualifies the name; it is never evidence that it is safe.
            scan_skipped.append({"ticker": name,
                                 "reason": f"history unreadable ({e.__class__.__name__})"})
            continue

        # Crash guard — inverted deliberately: fewer than 21 daily closes means
        # ret_20d cannot be computed, so the guard cannot clear the name.
        all_closes = sorted(daily_closes.keys())
        if len(all_closes) < 21:
            scan_skipped.append({"ticker": name,
                                 "reason": f"insufficient daily history for crash guard ({len(all_closes)}/21)"})
            continue
        ret20 = daily_closes[all_closes[-1]] / daily_closes[all_closes[-21]] - 1.0
        if ret20 <= CRASH_GUARD:
            scan_skipped.append({"ticker": name,
                                 "reason": f"crash guard: ret_20d {ret20*100:+.1f}%"})
            continue

        hits = detect_patterns_on_yesterday(bars, daily_closes,
                                            errors=det_errors, ticker=name,
                                            today=today)
        if hits:
            # "patterns" drives entries and the confluence count; "all_detected"
            # keeps the full picture for the log and for /live-patterns.
            pattern_fires.append({
                "t": t,
                "patterns":     [h for h in hits if h not in ENTRY_DISABLED_PATTERNS],
                "all_detected": hits,
                "held":         held,
            })

    # Price-file verdict for the whole scan. Written by every scan, and only by
    # a scan (the Friday and post-16:30 paths never read the files), under its
    # own timestamp so /live-patterns and live_cross can tell which run it
    # describes.
    data_gate = None
    if primary and not bar_checked:
        data_gate = (f"no readable 7-day price file for any of the "
                     f"{len(primary)} names; is app.py's sweep running?")
    elif bar_checked and len(bar_behind) / bar_checked > MAX_STALE_SHARE:
        data_gate = (f"price files behind — {len(bar_behind)} of {bar_checked} names "
                     f"not refreshed since the {want_session.isoformat()} session "
                     f"fully printed (newest refresh {newest_fetch:%Y-%m-%d %H:%M}); "
                     f"is app.py's sweep running?")
    elif bar_checked and len(bar_no_print) / bar_checked > MAX_STALE_SHARE:
        # Current files without that session in them. One thin name is normal
        # (and skipped on its own); a quarter of the large caps is not. Without
        # this every name was skipped and the run looked like "nothing fired".
        data_gate = (f"no trades on {want_session.isoformat()} in {len(bar_no_print)} of "
                     f"{bar_checked} price files that are otherwise current — was the "
                     f"exchange closed that day (a date missing from the holiday list), "
                     f"or is the feed serving an old window?")
    elif bar_ok and bar_complete / bar_ok < MIN_COMPLETE_SHARE:
        seen = (f"{newest_print // 60:02d}:{newest_print % 60:02d}"
                if newest_print is not None else "none")
        data_gate = (f"price files look cut short — only {bar_complete} of {bar_ok} names "
                     f"have a print from the last {BAR_TAIL_MIN} minutes of the "
                     f"{want_session.isoformat()} session (newest print {seen}); was the "
                     f"feed behind when they were fetched?")
    state["bar_health"] = {
        "ts":              now_local_ts,
        "expected":        want_session.isoformat(),
        "checked":         bar_checked,
        "behind":          len(bar_behind),
        "no_print":        len(bar_no_print),
        "complete":        bar_complete,
        "scanned":         bar_ok,
        "behind_sample":   bar_behind[:5],
        "no_print_sample": bar_no_print[:5],
        "newest_fetch":    (newest_fetch.replace(microsecond=0).isoformat()
                            if newest_fetch else None),
        "held":            bool(data_gate),
        "reason":          data_gate,
    }
    if data_gate:
        out(f"\n ENTRIES HELD THIS RUN — {data_gate}")
    elif bar_behind or bar_no_print:
        out(f"\n Price files: {len(bar_behind)} behind, {len(bar_no_print)} without a "
            f"{want_session.isoformat()} print, of {bar_checked} — those names were "
            f"not scanned.")

    # Detector health. A raise inside a detector is per-stock, but a detector
    # that trips on a shape common across the universe stops firing for
    # *everything* — and since live_cross counts these fires for its own
    # confluence gate, that silently drains two wallets while both logs look
    # normal. Summarised here so the run log and /live-patterns can say
    # "broken" instead of "no signal". Persisted via _persist_ui_snapshot so
    # every exit path — including the Friday / post-16:30 early returns, which
    # never scan — rewrites it and a healthy run clears a previous report.
    by_pattern = {}
    for e in det_errors:
        d = by_pattern.setdefault(e["pattern"], {"count": 0,
                                                 "sample": e["error"],
                                                 "sample_ticker": e["ticker"]})
        d["count"] += 1
    if by_pattern:
        out(f"\n--- DETECTOR ERRORS ({len(det_errors)} raise(s) across "
            f"{len(by_pattern)} pattern(s)) ---")
        for p, d in sorted(by_pattern.items(), key=lambda kv: -kv[1]["count"]):
            out(f"  !! {p:<22} raised on {d['count']} name(s) — "
                f"e.g. {d['sample_ticker']}: {d['sample']}")
    det_report = {"ts": now_local_ts,
                  "scanned": len(primary),
                  "by_pattern": by_pattern}

    # ── 6. Enter positions for unique fires (respecting cooldown / stem dedup) ──
    new_entries = []
    new_skipped = []
    # Block an entry whose holding period would contain a dividend ex-date or
    # an earnings report (added 2026-05-25 as a +-7-day window around today;
    # narrowed to the holding period in pat-7, 2026-11-19 — see
    # event_during_hold).
    events_cache = calendar_cache.load_cache()
    # A held scan enters nothing: data_gate goes out as this run's entry gate.
    for fire in ([] if data_gate else pattern_fires):
        if fire["held"]:
            # Already in this wallet. Detected and published for live_cross,
            # but not a candidate here and not a "blocked" fire either.
            continue
        t = fire["t"]
        name = t["name"]
        # Confluence gate (2026-06-13) — solo-pattern fires were net-negative
        # in the first 30 trades. CONFLUENCE_REQUIRED at module head can
        # disable this without other changes.
        if not fire["patterns"]:
            disabled = ", ".join(fire["all_detected"])
            new_skipped.append({"ticker": name,
                                "reason": f"only entry-disabled pattern(s): {disabled}"})
            continue
        if CONFLUENCE_REQUIRED and len(fire["patterns"]) < CONFLUENCE_MIN_COUNT:
            new_skipped.append({"ticker": name,
                                "reason": f"solo {fire['patterns'][0]} (confluence requires {CONFLUENCE_MIN_COUNT}+ patterns)"})
            continue
        stem = L.company_stem(name)
        if stem in held_stems:
            new_skipped.append({"ticker": name, "reason": f"duplicate stem '{stem}'"})
            continue
        if stem in foreign_stems:
            new_skipped.append({"ticker": name,
                                "reason": f"held in another wallet ({foreign_stems[stem]})"})
            continue
        blocked, why = event_during_hold(t["insref"], today, events_cache)
        if blocked:
            new_skipped.append({"ticker": name, "reason": f"event during the hold: {why}"})
            continue
        cd = ec.cooldown_status(recent_exits, name, today, COOLDOWN_DAYS, L.trading_days_between)
        if cd:
            if cd["kind"] == "SL":
                new_skipped.append({"ticker": name, "reason": f"SL cooldown {cd['tds']}/{COOLDOWN_DAYS}d since {cd['last_date']}"})
            else:
                new_skipped.append({"ticker": name, "reason": f"same-day re-entry blocked (just exited {cd['last_reason']})"})
            continue
        lq = live.get(name)
        # 'stale' here means the sanitiser above rejected this run's quote as
        # non-positive — never size a position off it.
        if (not lq or not lq.get("ok") or lq.get("last") in (None, 0)
                or lq.get("source") == "stale"):
            new_skipped.append({"ticker": name, "reason": "no live quote"})
            continue
        if state["cash"] < POS_MIN:
            new_skipped.append({"ticker": name, "reason": f"low cash {state['cash']:.0f}"})
            continue
        entry_price = lq.get("ask") or lq["last"]
        # Liquidity gate: this engine's 2026-08-24 Electrolux A fill was 53% of
        # that name's entire day volume. Caps the position rather than only
        # rejecting it, so a mid-liquidity ticker can still take a smaller size.
        liq = ec.liquidity_verdict(t["insref"], entry_price, lq)
        cap, liq_skip = ec.apply_liquidity_cap(liq, CAP_SIZE, POS_MIN)
        if liq_skip:
            new_skipped.append({"ticker": name, "reason": liq_skip})
            continue
        shares, cost = ec.position_size(state["cash"], entry_price, TARGET_SIZE, cap, POS_MIN)
        if shares <= 0:
            new_skipped.append({"ticker": name, "reason": f"size <{POS_MIN/1000:.0f}k after rounding"})
            continue
        tp_price = round(entry_price * (1 + TP_PCT), 4)
        sl_price = round(entry_price * (1 + SL_PCT), 4)
        exit_by  = L.add_trading_days(today, MAX_HOLD_DAYS)
        primary_pattern = fire["patterns"][0]    # take first if multiple fired
        fee = ec.courtage(cost)      # broker fee on the buy, see engine_common
        state["cash"] -= cost + fee
        state["positions"][name] = {
            "insref":           t["insref"],
            "entry_price":      entry_price,
            "shares":           shares,
            "entry_date":       today.isoformat(),
            "entry_ts":         now_local_ts,
            "tp":               tp_price,
            "sl":               sl_price,
            "target_exit_date": exit_by.isoformat(),
            "cost_sek":         cost,
            "entry_fee_sek":    fee,
            "signal_info": {
                "entry_tag":     "pattern",
                "conviction":    "normal",
                "pattern":       primary_pattern,
                "all_patterns":  fire["patterns"],
            },
            **V.stamp("patterns"),
        }
        held_stems.add(stem)
        new_entries.append({
            "ticker": name, "pattern": primary_pattern, "all_patterns": fire["patterns"],
            "entry": entry_price, "shares": shares, "cost": cost,
            "tp": tp_price, "sl": sl_price, "exit_by": exit_by.isoformat(),
        })
        notify.queue_buy("patterns", name, entry_price, shares, cost=cost,
                         tp=tp_price, sl=sl_price, exit_by=exit_by.isoformat(),
                         pattern=" + ".join(fire["patterns"]))

    # ── 7. Reporting ──────────────────────────────────────────────────────────
    open_value = sum(p["shares"] * (live.get(tk, {}).get("last") or p["entry_price"])
                     for tk, p in state["positions"].items())
    equity = state["cash"] + open_value
    realized = sum(t["pnl_sek"] for t in state["closed_trades"])
    out(f"\nWallet:    cash {state['cash']:>10,.0f}   open {open_value:>10,.0f}   "
        f"equity {equity:>10,.0f}  SEK")
    out(f"P&L:       realized {realized:+,.0f} SEK   "
        f"open positions {len(state['positions'])}   "
        f"closed trades {len(state['closed_trades'])}")

    if new_entries:
        out(f"\n--- NEW PATTERN ENTRIES ({len(new_entries)}) ---")
        for e in new_entries:
            out(f"  BUY [PAT]   {e['ticker']:<22} {e['shares']:>5} sh @ {e['entry']:.2f}  "
                f"= {e['cost']:>9,.0f} SEK   {e['pattern']}")
            out(f"      target {e['tp']:.2f} (+{TP_PCT*100:.2f}%)  "
                f"stop {e['sl']:.2f} ({SL_PCT*100:+.2f}%)  exit by {e['exit_by']}")
    else:
        out("\n--- NO NEW PATTERN ENTRIES ---")

    if new_skipped:
        out(f"\n--- PATTERN HITS SKIPPED ({len(new_skipped)}) ---")
        for s in new_skipped[:10]:
            out(f"  skipped {s['ticker']:<22} {s['reason']}")
        if len(new_skipped) > 10:
            out(f"  ... +{len(new_skipped) - 10} more skipped")

    if scan_skipped:
        out(f"\n--- NOT SCANNED ({len(scan_skipped)}) ---")
        for s in scan_skipped[:10]:
            out(f"  not scanned {s['ticker']:<22} {s['reason']}")
        if len(scan_skipped) > 10:
            out(f"  ... +{len(scan_skipped) - 10} more not scanned")

    _report_open(state, live, out)

    _persist_ui_snapshot(state, live, primary, skipped=new_skipped, ts=now_local_ts,
                         entry_gate=data_gate, detector_errors=det_report)
    # live_cross consumes this. "patterns" is the entry-eligible set, so a
    # disabled pattern can never reach Cross as a tradable fire either. `held`
    # marks a name this wallet already owns: still a fire as far as Cross is
    # concerned (see the scan loop).
    state["recent_pattern_fires"] = [
        {"ticker": f["t"]["name"], "patterns": f["patterns"],
         "all_detected": f["all_detected"], "held": f["held"], "ts": now_local_ts}
        for f in pattern_fires[-50:]
    ]

    save_state(state)
    notify.flush(out=out)     # only after the wallet is written — see lib/notify.py
    log.close()


def _report_open(state, live, out):
    ec.report_open(state, live, out, "  [PAT]     ")


def _persist_ui_snapshot(state, live, primary=(), skipped=(), entry_gate=None, ts=None,
                         detector_errors=None):
    """Refresh the UI-facing fields (`ticker_paths`, `last_quotes`) from this
    run's live quotes.

    Must run on *every* exit path. The Friday and post-16:30 branches return
    before the entry stage, and they used to call save_state() without touching
    this — so last_run kept advancing while /live-patterns redrew whatever
    prices the last full run had left behind. The Open positions table looked
    live and was frozen, and tickers closed since that run lingered as orphan
    keys in last_quotes.

    Quotes are keyed on the open positions only. Prior known-good quotes are
    preserved when this run's fetch failed or fell back to a synthetic price
    (build_quote_snapshot re-tags those 'stale') — same rationale as
    live_signals: never display an entry-price placeholder as 'Current'.

    `primary` is the scanned universe, empty on the early-return paths — those
    still refresh every open position's path from its insref below.
    """
    # ticker -> stock-page rel_path for UI click-through (mirrors
    # live_signals.py). rel_path matches what /view?path=... expects.
    ticker_paths = state.get("ticker_paths", {}) or {}
    for t in primary:
        if t.get("folder"):
            ticker_paths[t["name"]] = f"Equity/SEK/{t['folder']}"
    for tk, pos in state["positions"].items():
        if tk in ticker_paths:
            continue
        insref = pos.get("insref")
        if insref:
            folder, _ = L._find_history_csv(insref)
            if folder:
                ticker_paths[tk] = f"Equity/SEK/{folder}"
    state["ticker_paths"] = ticker_paths

    prior_quotes = state.get("last_quotes", {}) or {}
    state["last_quotes"] = ec.build_quote_snapshot(
        state["positions"].keys(), live, prior_quotes, "live-patterns")

    # This run's gate decisions, for the "Blocked this run" panel. Written here
    # rather than at the entry stage precisely because the Friday and post-16:30
    # branches never reach that stage: leaving the field alone would republish
    # the previous run's rejections under a fresh `last_run`, which is the
    # stale-data-behind-a-fresh-timestamp trap that hid frozen prices on this
    # same page for weeks. `entry_gate` says *why* nothing was evaluated, which
    # is strictly more informative than an empty list.
    state["last_skipped"]     = [{**s, "ts": ts} for s in (skipped or ())]
    state["last_entry_gate"]  = entry_gate

    # Detector health, same reasoning as last_skipped: written on every exit
    # path so a report from an earlier run can never survive behind a fresh
    # `last_run`. The Friday and post-16:30 branches never scan, so they clear
    # it (scanned: 0) rather than republishing an older run's raises.
    state["detector_errors"] = (detector_errors if detector_errors is not None
                                else {"ts": ts, "scanned": 0, "by_pattern": {}})


if __name__ == "__main__":
    main()
