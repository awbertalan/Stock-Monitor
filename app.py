from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor
import sys
import threading, webbrowser, json, urllib.parse, urllib.error, os, csv, time, re, random

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))

import webController
import webScrapper
import infoScrapper
import newsScrapper
import tradesScrapper
import ohlc_capture
import calendar_cache
import env_loader
import engine_common as ec
import version as V

BASE_DIR   = os.path.dirname(os.path.abspath(__file__))
WEB_DIR    = os.path.join(BASE_DIR, "web")
STATE_DIR  = os.path.join(BASE_DIR, "state")
LOGS_DIR   = os.path.join(BASE_DIR, "logs")

OMXS30_NAMES = {
    'ABB', 'AlfaLaval', 'AssaAbloyB', 'AstraZeneca',
    'AtlasCopcoA', 'AtlasCopcoB', 'Boliden', 'ElectroluxB',
    'EpirocA', 'EpirocB', 'EricssonB', 'EssityB', 'Evolution',
    'GetingeB', 'HMB', 'HexagonB', 'IndustrivrdenC',
    'InvestorB', 'KinnevikB', 'NibeIndustrierB', 'NordeaBank',
    'Sandvik', 'SEBA', 'Sinch', 'SkanskaB', 'SKFB',
    'HandelsbankenA', 'Tele2B', 'TeliaCompany', 'VolvoB',
}
INST_DIR   = os.path.join(BASE_DIR, "Instrumenttype")

MARKET_INDICES = [
    {"name": "OMXS30",    "path": "Index/SEK/6485_OMXStockholm30Index",        "fname": "OMXStockholm30Index_6485_7d.csv"},
    {"name": "Dow Jones", "path": "Index/USD/39485_DowJonesIndustrialAverage",  "fname": "DowJonesIndustrialAverage_39485_7d.csv"},
    {"name": "S&P 500",   "path": "Index/USD/72823_SP500",                      "fname": "SP500_72823_7d.csv"},
    {"name": "NASDAQ 100","path": "Index/USD/39486_NASDAQ100",                  "fname": "NASDAQ100_39486_7d.csv"},
    {"name": "DAX",       "path": "Index/EUR/72822_DAX",                        "fname": "DAX_72822_7d.csv"},
]
INDEX_PATH     = os.path.join(STATE_DIR, "stock_index.json")
HISTORY_PATH   = os.path.join(STATE_DIR, "scrape_history.json")
SETTINGS_PATH  = os.path.join(STATE_DIR, "settings.json")
DEAD_INSTRUMENTS_PATH = os.path.join(STATE_DIR, "dead_instruments.json")
WATCHLIST_PATH = os.path.join(STATE_DIR, "watchlist.json")
ALERTS_PATH    = os.path.join(STATE_DIR, "alerts.json")
NAMES_CSV_PATH = os.path.join(BASE_DIR, "stock_names.csv")
PAPER_TRADES_PATH = os.path.join(STATE_DIR, "paper_trades.json")
LIVE_PORTFOLIO_PATH  = os.path.join(STATE_DIR, "live_portfolio.json")
LIVE_LOG_PATH        = os.path.join(LOGS_DIR,  "live_signals.log")
LIVE_SCRIPT_PATH     = os.path.join(BASE_DIR,  "live_signals.py")
LIVE_APPROVED_PATH    = os.path.join(STATE_DIR, "live_approved.json")
LIVE_FORCE_ENTRY_PATH = os.path.join(STATE_DIR, "live_force_entry.json")
LIVE_FORCE_SELL_PATH  = os.path.join(STATE_DIR, "live_force_sell.json")
LIVE_LIMIT_ORDERS_PATH = os.path.join(STATE_DIR, "live_limit_orders.json")
LIVE_PATTERNS_PORTFOLIO_PATH  = os.path.join(STATE_DIR, "live_patterns_portfolio.json")
LIVE_PATTERNS_LOG_PATH        = os.path.join(LOGS_DIR,  "live_patterns.log")
LIVE_PATTERNS_FORCE_SELL_PATH = os.path.join(STATE_DIR, "live_patterns_force_sell.json")
LIVE_CROSS_PORTFOLIO_PATH  = os.path.join(STATE_DIR, "live_cross_portfolio.json")
LIVE_CROSS_LOG_PATH        = os.path.join(LOGS_DIR,  "live_cross.log")
LIVE_CROSS_APPROVED_PATH   = os.path.join(STATE_DIR, "live_cross_approved.json")
LIVE_CROSS_FORCE_SELL_PATH = os.path.join(STATE_DIR, "live_cross_force_sell.json")
LIVE_BREAKOUT_PORTFOLIO_PATH  = os.path.join(STATE_DIR, "live_breakout_portfolio.json")
LIVE_BREAKOUT_LOG_PATH        = os.path.join(LOGS_DIR,  "live_breakout.log")
LIVE_BREAKOUT_FORCE_SELL_PATH = os.path.join(STATE_DIR, "live_breakout_force_sell.json")


def _load_names():
    """Return {insref_int: (raw_name, isin, mlist)} from stock_names.csv (4 columns)."""
    names = {}
    try:
        with open(NAMES_CSV_PATH, newline='', encoding='utf-8') as f:
            for row in csv.reader(f):
                if len(row) >= 2:
                    try:
                        insref = int(row[0])
                        name   = row[1]
                        isin   = row[2] if len(row) >= 3 else ""
                        mlist  = row[3] if len(row) >= 4 else ""
                        names[insref] = (name, isin, mlist)
                    except ValueError:
                        pass
    except FileNotFoundError:
        pass
    return names

# Cap-tier labels as they appear in the last column of stock_names.csv. The live
# engines only trade the three Stockholm cap tiers (build_universe() filters on
# exactly those), but a position taken before a name moved list should still
# render a truthful pill, so the other Nordic lists are mapped too.
TIER_LABELS = ("large cap", "mid cap", "small cap", "first north", "spotlight")

_tier_cache      = {"mtime": None, "map": {}}
_tier_cache_lock = threading.Lock()


def _live_tier_map():
    """{ticker_name: cap tier} from stock_names.csv, cached on the file's mtime.

    Keyed by display name (not insref) because that is what the live engines
    write into their state and what the live pages render. Only ~500 of the
    ~59k rows carry a tier label, so the payload stays small.
    """
    try:
        mtime = os.path.getmtime(NAMES_CSV_PATH)
    except OSError:
        return {}
    with _tier_cache_lock:
        if _tier_cache["mtime"] == mtime:
            return _tier_cache["map"]
    tiers = {}
    try:
        with open(NAMES_CSV_PATH, newline='', encoding='utf-8') as f:
            for row in csv.reader(f):
                if len(row) < 4:
                    continue
                # Column 3 explicitly, never row[-1]: stock_names.csv gained
                # sector columns (4,5) on 2026-08-31, so the last column is no
                # longer the cap tier.
                tier = row[3].strip().lower()
                if tier in TIER_LABELS:
                    tiers[row[1]] = tier
    except OSError:
        return {}
    with _tier_cache_lock:
        _tier_cache["mtime"] = mtime
        _tier_cache["map"]   = tiers
    return tiers


_watchlist_lock     = threading.Lock()
_alerts_lock        = threading.Lock()
_paper_trades_lock  = threading.Lock()
_live_run_lock      = threading.Lock()
_live_running       = {"running": False, "started_at": None}
_live_approved_lock              = threading.Lock()
_live_force_entry_lock           = threading.Lock()
_live_force_sell_lock            = threading.Lock()
_live_patterns_force_sell_lock   = threading.Lock()
_live_cross_approved_lock        = threading.Lock()
_live_cross_force_sell_lock      = threading.Lock()
_live_breakout_force_sell_lock   = threading.Lock()
_live_limit_orders_lock          = threading.Lock()
_dashboard_cache    = {}
_dashboard_cache_lock = threading.Lock()
_csv_span_cache       = {}
_csv_span_cache_lock  = threading.Lock()


def _read_watchlist():
    try:
        with open(WATCHLIST_PATH, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _write_watchlist(wl):
    ec.write_json_atomic(WATCHLIST_PATH, wl, ensure_ascii=False, indent=None)


def _read_alerts():
    try:
        with open(ALERTS_PATH, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _write_alerts(alerts):
    ec.write_json_atomic(ALERTS_PATH, alerts, ensure_ascii=False)


def _read_paper_trades():
    try:
        with open(PAPER_TRADES_PATH, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _read_live_portfolio():
    try:
        with open(LIVE_PORTFOLIO_PATH, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"cash": 500000, "wallet_start": 500000, "positions": {},
                "closed_trades": [], "last_run": None}


def _read_live_patterns_portfolio():
    try:
        with open(LIVE_PATTERNS_PORTFOLIO_PATH, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"cash": 500000, "wallet_start": 500000, "positions": {},
                "closed_trades": [], "last_run": None}


def _read_live_cross_portfolio():
    try:
        with open(LIVE_CROSS_PORTFOLIO_PATH, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"cash": 500000, "wallet_start": 500000, "positions": {},
                "closed_trades": [], "pending_candidates": [], "last_run": None}


def _read_live_breakout_portfolio():
    try:
        with open(LIVE_BREAKOUT_PORTFOLIO_PATH, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"cash": 1000000, "wallet_start": 1000000, "positions": {},
                "closed_trades": [], "last_run": None}


def _shown(wallet):
    """The wallet as the pages show it: every figure after broker fees.

    Trades the engines booked under the cost model already are. Older ones
    get an estimated fee here, on a copy, each time the wallet is read
    (ec.costs_view); the file on disk is never rewritten. Used for what is
    served to a page and for the per-version rollup, and for nothing that
    feeds back into an engine or a wallet file. Fails soft to the stored
    wallet: a page showing before-cost figures beats a page that is down."""
    try:
        return ec.costs_view(wallet)
    except Exception as e:
        print(f"[costs] could not build the after-costs view: {e!r}")
        return wallet


# ── changelog / version ledger ───────────────────────────────────────────────
# CHANGELOG.json carries two version tiers (see lib/version.py). The page wants
# the ledger *plus* what each strategy version actually did to the P&L, which
# means rolling up the three wallets by strategy_version here rather than making
# the page fetch and join all three itself.

_CHANGELOG_WALLET_READERS = {
    "signals":  lambda: _read_live_portfolio(),
    "patterns": lambda: _read_live_patterns_portfolio(),
    "cross":    lambda: _read_live_cross_portfolio(),
    "breakout": lambda: _read_live_breakout_portfolio(),
}


def _version_performance():
    """{engine: {strategy_version: {closed, scored, wins, wr, avg_ret, pnl, open}}}

    Scoring follows the same rule as the live pages: realised P&L counts every
    exit, but win rate and average return count only *scored* trades — STALE
    exits are positions the engine was not running to manage, so their price
    reflects when it came back rather than any strategy rule.
    """
    out = {}
    for engine, read in _CHANGELOG_WALLET_READERS.items():
        try:
            st = _shown(read())     # after broker fees, like the live pages
        except Exception:
            continue
        buckets = {}

        def bucket(ver):
            return buckets.setdefault(ver or "unversioned", {
                "closed": 0, "scored": 0, "wins": 0, "pnl": 0.0,
                "ret_sum": 0.0, "open": 0, "backfilled": 0,
            })

        for tr in st.get("closed_trades") or []:
            b = bucket(tr.get("strategy_version"))
            b["closed"] += 1
            b["pnl"] += float(tr.get("pnl_sek") or 0.0)
            if tr.get("version_source") == "backfilled":
                b["backfilled"] += 1
            if tr.get("reason") != "STALE" and not tr.get("unmanaged"):
                b["scored"] += 1
                b["ret_sum"] += float(tr.get("ret_pct") or 0.0)
                if float(tr.get("pnl_sek") or 0.0) > 0:
                    b["wins"] += 1
        for pos in (st.get("positions") or {}).values():
            b = bucket(pos.get("strategy_version"))
            b["open"] += 1
            if pos.get("version_source") == "backfilled":
                b["backfilled"] += 1

        for b in buckets.values():
            b["wr"]      = (b["wins"] / b["scored"]) if b["scored"] else None
            b["avg_ret"] = (b["ret_sum"] / b["scored"]) if b["scored"] else None
            b.pop("ret_sum")
        out[engine] = buckets
    return out


def _changelog_data():
    led = V.ledger()
    if not led:
        return {"error": "CHANGELOG.json not readable", "entries": []}
    return {
        "app_version":       led.get("app_version"),
        "strategy_versions": led.get("strategy_versions") or {},
        "engines":           led.get("engines") or {},
        "strategy_history":  led.get("strategy_history") or {},
        "entries":           led.get("entries") or [],
        "performance":       _version_performance(),
    }


# ── live engine health ───────────────────────────────────────────────────────
# Two multi-week outages ran completely unnoticed: the engines were dark from
# 2026-06-16 to 2026-07-28, and the EOD sweep + daily OHLC capture were blocked
# by a 6-second clock bug from 2026-06-13 to 2026-08-18. Nothing in the UI showed
# either. These checks exist so silent death is loud.

_HEALTH_ENGINES = (
    ("Signals",  "live_portfolio.json"),
    ("Patterns", "live_patterns_portfolio.json"),
    ("Cross",    "live_cross_portfolio.json"),
    ("Breakout", "live_breakout_portfolio.json"),
)

# Same labels as _HEALTH_ENGINES, paired with the force-sell queue each wallet
# reads, so an orphaned entry can be named after the engine it is armed against.
_HEALTH_FORCE_SELLS = (
    ("Signals",  LIVE_FORCE_SELL_PATH),
    ("Patterns", LIVE_PATTERNS_FORCE_SELL_PATH),
    ("Cross",    LIVE_CROSS_FORCE_SELL_PATH),
    ("Breakout", LIVE_BREAKOUT_FORCE_SELL_PATH),
)

_MARKET_OPEN_MIN  = 9 * 60
_MARKET_CLOSE_MIN = 17 * 60 + 30
# Off-hours an engine can only be judged on whether it was still alive AT the
# close (the session's own close, 13:00 on a half-day), not merely at some point
# during the day — see the else: branch in _live_health(). 30 minutes of slack
# absorbs a Mac that sleeps a little early.
_HEALTH_SESSION_SLACK_MIN = 30

_ENGINE_CAL = None


def _engine_calendar():
    """(is_trading_day(date), close_minute(date)) from the engines' own calendar
    — exchange holidays and 13:00 half-days included — or weekday / 17:30
    fallbacks if live_signals cannot be imported. The health checks used the
    fallbacks unconditionally, so every holiday and half-day read as a missed or
    cut-short session: Patterns stops stamping last_run whenever the market is
    closed, and its row went critical (with a push) on each one."""
    global _ENGINE_CAL
    if _ENGINE_CAL is None:
        try:
            import live_signals as _L

            def _close_min(d):
                h, m = _L.market_close_for(d)
                return h * 60 + m
            _ENGINE_CAL = (_L.is_trading_day, _close_min)
        except Exception:
            _ENGINE_CAL = (lambda d: d.weekday() < 5, lambda d: _MARKET_CLOSE_MIN)
    return _ENGINE_CAL


def _market_is_open(now):
    is_td, close_min = _engine_calendar()
    m = now.hour * 60 + now.minute
    return is_td(now.date()) and _MARKET_OPEN_MIN <= m < close_min(now.date())


# A stock page refreshes its instrument on a timer (30 s by default), one
# Millistream request per tick per open tab. Outside the session there is
# nothing new to fetch. The feed runs 15 minutes behind, so the day's last
# prints land by about close + 15; twenty minutes covers that.
_AUTO_REFRESH_GRACE_MIN = 20
# The only instruments whose session we actually know: the engines' calendar is
# Nasdaq Stockholm's share market, and the SEK indices are computed over it.
_STOCKHOLM_SESSION_TYPES = ("Equity", "Index")


def _auto_refresh_skip_reason(now, inst_type, currency):
    """Why a timer-driven single-stock refresh would bring nothing new, as a
    short phrase for the page, or None when it is worth one request.

    Stockholm shares and SEK indices follow the engines' calendar: a trading
    day, from the open until the feed has caught up with the close (13:00 on a
    half-day). For everything else we hold no calendar. US indices trade until
    22:00 here, Tokyo trades overnight, and SEK certificates and warrants have
    evening sessions, so for those only the weekend is certain."""
    if currency == "SEK" and inst_type in _STOCKHOLM_SESSION_TYPES:
        is_td, close_min = _engine_calendar()
        d, m = now.date(), now.hour * 60 + now.minute
        if not is_td(d):
            return "Stockholm market closed today"
        if not (_MARKET_OPEN_MIN <= m < close_min(d) + _AUTO_REFRESH_GRACE_MIN):
            return "Stockholm market closed"
        return None
    return "weekend" if now.weekday() >= 5 else None


def _last_completed_session(now):
    """Date of the most recent trading day whose close (17:30, 13:00 on a
    half-day) has already passed.

    Used instead of a plain wall-clock age so an overnight or weekend sleep does
    not read as a fault — the engines legitimately do not tick while the Mac is
    asleep, and only a *missed session* is worth alarming on.
    """
    import datetime as _dt
    is_td, close_min = _engine_calendar()
    d = now.date()
    if is_td(d) and (now.hour * 60 + now.minute) >= close_min(d):
        return d
    while True:
        d -= _dt.timedelta(days=1)
        if is_td(d):
            return d


def _parse_stamp(val):
    """An engine's ISO timestamp as an aware datetime (naive reads as UTC)."""
    import datetime as _dt
    if not val:
        return None
    try:
        dt = _dt.datetime.fromisoformat(val)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=_dt.timezone.utc)


def _session_coverage(stamp, session, close_min):
    """(status, detail) for an engine whose last in-session tick was `stamp`,
    judged after the `session` close; detail is None when it was covered.

    It has to have been alive for the session — and alive until its CLOSE. A
    date-only test called an engine that ticked once at 09:03 and then died (the
    exit-78 failure mode: every later tick exits with no output) "ok" all the
    way to the next open, which is exactly the window someone is most likely to
    glance at the banner. Everything after the last stamp — stops, 7-day
    timeouts, the EOD sweep — did not run.
    """
    local = stamp.astimezone()
    if local.date() < session:
        return "critical", f"no run during the {session.isoformat()} session"
    stopped_min = local.hour * 60 + local.minute
    if local.date() == session and stopped_min < close_min - _HEALTH_SESSION_SLACK_MIN:
        short_h = (close_min - stopped_min) / 60.0
        # A tick or two short of the close is a machine sleeping early;
        # hours short means the session ran unattended.
        return ("warn" if short_h <= 2 else "critical",
                f"last ran at {local.strftime('%H:%M')}, {short_h:.1f}h before "
                f"the {session.isoformat()} close")
    return "ok", None


# The 'All N engines' row stands for ONE fault (the Mac asleep, the scheduler
# dead), so it is only used when every engine stopped within this many minutes
# of the others. An engine that stopped earlier has a fault of its own, and the
# merged row used to hide it behind the healthiest engine's milder status.
_HEALTH_COLLAPSE_SPREAD_MIN = 15

# 'Price sweep' row. The scheduler polls every _AUTO_REFRESH_POLL_S and starts a
# due sweep at once, so a sweep can only be late if the scheduler stopped, the
# sweep hangs, or scheduled sweeps are switched off.
_SWEEP_STALL_S        = 5 * 60    # scheduler silent this long = stopped
_SWEEP_SLOW_MIN       = 60        # a sweep still running after this = stuck
_SWEEP_MAX_FAIL_SHARE = 0.10      # more instruments than this failing = warn

# Engine runs that failed part-way, written by live_signals' __main__ and
# cleared by the engine's next clean run.
ENGINE_CRASHES_PATH = os.path.join(STATE_DIR, "engine_crashes.json")
_CRASH_LABELS = {"signals": "Signals", "patterns": "Patterns",
                 "cross": "Cross", "breakout": "Breakout"}


def _stamps_agree(stamps, open_now):
    """Did every engine stop within _HEALTH_COLLAPSE_SPREAD_MIN of the others?
    Judged on the stamp the rows were judged on: last_run while the market is
    open, the last in-session tick otherwise."""
    ts = [s[0] if open_now else s[1] for s in stamps]
    return (max(ts) - min(ts)).total_seconds() / 60.0 <= _HEALTH_COLLAPSE_SPREAD_MIN


def _sweep_health(now_wall=None):
    """Health row for the scheduled price sweep (the job that rewrites every
    stock's price files; Patterns holds its buys when they fall behind). It had
    no row at all, so a dead sweep showed up only as Patterns going quiet."""
    import datetime as _dt
    now_wall = time.time() if now_wall is None else now_wall
    st = dict(_refresh_all_status)
    fin = st.get("finished_at")
    last = (_dt.datetime.fromtimestamp(fin).strftime("%Y-%m-%d %H:%M")
            if isinstance(fin, (int, float)) else None)
    row = lambda status, detail: {"name": "Price sweep", "status": status,
                                  "last": last, "detail": detail}
    try:
        enabled = _load_settings().get("auto_refresh_enabled", True)
    except Exception:
        enabled = True
    if not enabled:
        return row("warn", "scheduled sweeps are switched off in Settings, so the price "
                           "files only change on Update All")
    if st.get("running"):
        started = st.get("started_at")
        mins = (now_wall - started) / 60.0 if isinstance(started, (int, float)) else None
        prog = f" ({st.get('done', 0)}/{st.get('total', 0)})" if st.get("total") else ""
        if mins is not None and mins > _SWEEP_SLOW_MIN:
            return row("warn", f"still running after {mins:.0f} min{prog}")
        return row("ok", "running" + prog)
    poll = _AUTO_REFRESH_SCHED.get("last_poll")
    if not isinstance(poll, (int, float)) or now_wall - poll > _SWEEP_STALL_S:
        ago = f"{(now_wall - poll) / 60:.0f} min ago" if isinstance(poll, (int, float)) else "never"
        return row("critical", f"the sweep scheduler has stopped (last check {ago}); "
                               f"restart the server")
    if fin is None:
        return row("ok", "no sweep has finished since the server started")
    msg = str(st.get("message") or "")
    if st.get("ok") is False:
        return row("warn", f"the last sweep failed: {msg[:200]}")
    fetched = max(0, (st.get("total") or 0) - (st.get("skipped") or 0))
    errs = (st.get("errors") or 0) + (st.get("soft") or 0)
    if fetched and errs / fetched > _SWEEP_MAX_FAIL_SHARE:
        return row("warn", f"the last sweep failed or wrote nothing for {errs} of "
                           f"{fetched} instruments")
    return row("ok", f"last finished {(now_wall - fin) / 60:.0f} min ago")


def _crash_rows():
    """One row per engine whose last run failed part-way. Its sales are saved
    before anything else, so the wallet's last_run kept moving and the engine
    row read ok while its scan, buys and page data had stopped."""
    data = ec.read_json(ENGINE_CRASHES_PATH, {})
    rows = []
    for key, c in sorted((data or {}).items() if isinstance(data, dict) else []):
        if not isinstance(c, dict):
            continue
        n = c.get("count") if isinstance(c.get("count"), int) and c.get("count") > 0 else 1
        ts = str(c.get("ts") or "?").replace("T", " ")[:16]
        since = str(c.get("since") or c.get("ts") or "?").replace("T", " ")[:16]
        when = (f"failed on its last {n} runs, since {since}" if n > 1
                else f"its run at {ts} failed")
        where = f" at {c['where']}" if c.get("where") else ""
        rows.append({"name": f"{_CRASH_LABELS.get(key, key)} run",
                     "status": "critical" if n >= 3 else "warn",
                     "last": c.get("ts"),
                     "detail": (f"{when}: {c.get('error') or 'unknown error'}{where}. The run "
                                f"stopped part-way, so whatever comes after that point (scan, "
                                f"buys, page data) did not happen")})
    return rows


def _live_health():
    import datetime as _dt
    now      = _dt.datetime.now()
    now_utc  = _dt.datetime.now(_dt.timezone.utc)
    open_now = _market_is_open(now)
    session  = _last_completed_session(now)
    is_td, close_min = _engine_calendar()

    engines = []
    states  = {}
    stamps  = []      # (last_run, last in-session tick, faulted) per stamped engine
    for label, fname in _HEALTH_ENGINES:
        try:
            with open(os.path.join(STATE_DIR, fname), encoding='utf-8') as f:
                st = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            engines.append({"name": label, "status": "critical", "age_min": None,
                            "detail": "state file unreadable"})
            continue
        states[label] = st

        dt = _parse_stamp(st.get("last_run"))
        if dt is None:
            engines.append({"name": label, "status": "critical", "age_min": None,
                            "detail": "never run"})
            continue

        age_min = (now_utc - dt).total_seconds() / 60.0
        if open_now:
            # Ticks every 3 min (launchd StartInterval 180) while the market runs.
            status = "ok" if age_min <= 30 else ("warn" if age_min <= 90 else "critical")
            detail = f"last run {age_min:.0f} min ago"
            sess_dt = dt
        else:
            # Off-hours, judged on the last IN-SESSION tick. Signals, Cross and
            # Breakout save on every tick around the clock, so on last_run one
            # post-close tick from a Mac waking briefly read "ok" after a
            # session they slept through, while Patterns — which never saves
            # with the market closed — went critical alone and took the blame
            # for the Mac (2026-10-29/30). A wallet not stamped since that fix
            # falls back to last_run until its first in-session tick.
            sess_dt = _parse_stamp(st.get("last_session_run")) or dt
            status, detail = _session_coverage(sess_dt, session, close_min(session))
            if detail is None:
                detail = f"last run {age_min / 60:.0f}h ago"
        engines.append({"name": label, "status": status,
                        "age_min": round(age_min, 1), "detail": detail})
        stamps.append((dt, sess_dt, status != "ok"))

    # All engines run from one LaunchAgent chain on one Mac, so when EVERY one
    # is behind it is one fault — the Mac asleep or off, or the scheduler dead —
    # not four rows, and not whichever engine happened to show it. Ticks since
    # the close tell those apart: the scheduler is alive, so the gap was sleep.
    if (len(engines) > 1 and len(stamps) == len(engines) and all(f for _, _, f in stamps)
            and _stamps_agree(stamps, open_now)):
        latest  = max(r for r, _, _ in stamps)
        age_min = (now_utc - latest).total_seconds() / 60.0
        if open_now:
            status = "warn" if age_min <= 90 else "critical"
            detail = f"none has run for {age_min:.0f} min"
        else:
            cm = close_min(session)
            status, detail = _session_coverage(max(s for _, s, _ in stamps),
                                               session, cm)
            closed_at = _dt.datetime.combine(
                session, _dt.time(cm // 60, cm % 60)).astimezone()
            if latest > closed_at:
                detail = f"Mac asleep or off — {detail} (ticking again since the close)"
            else:
                detail += ", and none has run since"
        engines = [{"name": f"All {len(engines)} engines", "status": status,
                    "age_min": round(age_min, 1), "detail": detail}]

    # OHLC capture and the EOD sweep are date-keyed and driven by live_signals.
    jobs = []
    try:
        with open(LIVE_PORTFOLIO_PATH, encoding='utf-8') as f:
            sig = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        sig = {}
    for label, key in (("OHLC capture", "last_ohlc_capture_date"),
                       ("EOD sweep",    "last_eod_sweep_date")):
        val = sig.get(key)
        if not val:
            jobs.append({"name": label, "status": "critical", "last": None,
                         "detail": "never completed"})
            continue
        try:
            d = _dt.date.fromisoformat(val)
        except ValueError:
            jobs.append({"name": label, "status": "critical", "last": val,
                         "detail": "unparseable date"})
            continue
        behind = sum(1 for n in range(1, (session - d).days + 1)
                     if is_td(d + _dt.timedelta(days=n)))
        status = "ok" if behind == 0 else ("warn" if behind == 1 else "critical")
        jobs.append({"name": label, "status": status, "last": val,
                     "detail": ("current" if behind == 0
                                else f"{behind} trading day{'s' if behind > 1 else ''} behind")})

    # Event calendar. Its ±7d gate blocks entries in all three engines and fails
    # OPEN on an empty or broken cache, so a dead refresh reads exactly like
    # "nothing scheduled". cache_health() was written for this row but had no
    # caller, and the cache sat 10 days stale (2026-10-15..26) unnoticed. One
    # trading day behind is normal — the refresh runs in the EOD sweep, after the
    # 17:30 session-complete mark — and harmless for a ±7-day window.
    try:
        ch = calendar_cache.cache_health()
    except Exception as e:
        ch = {"load_error": str(e)}
    cal_last = (ch.get("fetched_at") or "")[:10] or None
    if ch.get("load_error") or not ch.get("covered"):
        jobs.append({"name": "Event calendar", "status": "critical", "last": cal_last,
                     "detail": "cache unreadable or empty — the ±7d entry gate is off"})
    else:
        def _sessions_since(iso):
            try:
                day = _dt.datetime.fromisoformat(iso).astimezone().date()
            except (TypeError, ValueError):
                return None
            return sum(1 for n in range(1, (session - day).days + 1)
                       if is_td(day + _dt.timedelta(days=n)))
        behind = _sessions_since(ch.get("fetched_at"))
        failed = ch.get("failed") or 0
        # A partial refresh never re-stamps fetched_at (refresh_cache keeps it
        # stale so the next sweep retries), so one stock that always fails would
        # pin this row at critical and mask every later fault. When only a few
        # stocks fail, judge recency by the last attempt; the failures still
        # hold the row at warn.
        if failed and failed <= max(5, (ch.get("covered") or 0) // 10):
            behind = _sessions_since(ch.get("refresh_attempted_at"))
        if behind is None:
            status, detail = "critical", "never refreshed"
        elif behind <= 1:
            status, detail = "ok", "current"
        else:
            status = "warn" if behind == 2 else "critical"
            detail = f"{behind} trading days since the last refresh"
        if failed:
            if status == "ok":
                status = "warn"
            detail += f"; {failed} stock(s) failed on the last attempt"
        jobs.append({"name": "Event calendar", "status": status,
                     "last": cal_last, "detail": detail})

    # Stranded "Sell now" intent. A queued ticker is consumed only when THAT
    # ticker exits with reason MANUAL, so one queued against a position that had
    # already closed is never consumed — and apply_exit_checks tests the queue
    # ahead of TP/SL/TIMEOUT, so it market-sells the NEXT position opened in that
    # name. POST /live-*-force-sell now refuses those at the door, but an entry
    # stranded before that guard existed is still armed and was rendered nowhere:
    # the pages draw the Sell-now state only inside open-position rows, so a
    # queue entry with no row to sit in is invisible. It belongs in the banner.
    for label, path in _HEALTH_FORCE_SELLS:
        st = states.get(label)
        if st is None:
            continue          # wallet already reported critical; nothing to match against
        orphans = sorted(t for t in _read_force_sell_file(path)
                         if t not in (st.get("positions") or {}))
        if orphans:
            jobs.append({"name": f"{label} sell-now queue", "status": "critical",
                         "last": None,
                         "detail": ("queued with no open position: "
                                    + ", ".join(orphans)
                                    + " — armed, and will market-sell the next "
                                      "position opened in that name")})

    # Held names without a real quote for NO_QUOTE_FLAG_SESSIONS+ sessions
    # (apply_exit_checks writes unquoted_positions). Never sold by the engine;
    # the owner decides with Sell now, which books the last real price.
    for label, _fname in _HEALTH_ENGINES:
        st = states.get(label)
        if not st:
            continue
        held = st.get("positions") or {}
        unq = [u for u in (st.get("unquoted_positions") or [])
               if isinstance(u, dict) and u.get("ticker") in held]
        if unq:
            jobs.append({"name": f"{label} positions without quotes", "status": "warn",
                         "last": None,
                         "detail": "; ".join(
                             f"{u['ticker']}: none for {u.get('sessions')} sessions, last real "
                             f"price {u.get('last_price')} on {u.get('since')}" for u in unq)
                             + " — never sold automatically; Sell now books that last price, "
                               "marked unmanaged and left out of the win rate"})

    try:
        jobs.append(_sweep_health())
    except Exception as e:                         # noqa: BLE001
        jobs.append({"name": "Price sweep", "status": "warn", "last": None,
                     "detail": f"could not be checked: {e!r}"})
    try:
        jobs.extend(_crash_rows())
    except Exception as e:                         # noqa: BLE001
        jobs.append({"name": "Engine runs", "status": "warn", "last": None,
                     "detail": f"crash record unreadable: {e!r}"})

    rank  = {"ok": 0, "warn": 1, "critical": 2}
    items = engines + jobs
    worst = max((i["status"] for i in items), key=lambda s: rank[s]) if items else "ok"
    return {"worst": worst, "market_open": open_now,
            "session": session.isoformat(), "engines": engines, "jobs": jobs}


# _live_health() had exactly one consumer: a banner the live pages draw when a
# browser opens them. That reproduces the precondition of the outages above — a
# banner in a UI nobody opened for six weeks is still nothing. This loop pushes
# the same verdict through lib/notify (the phone sink the engines already use)
# so silent death is loud without a browser.
#
# It pushes on TRANSITION, not on every check, and the "already alerted" memory
# is in-process only: this server must not write into state/, which the engines
# own. A restart therefore re-alerts once while a fault is still standing, which
# is the right way round. It is deliberately only half the fix — it still needs
# THIS process to be alive; a LaunchAgent-driven watchdog script is the other.
_HEALTH_WATCH_INTERVAL_S = 15 * 60


# A pass that comes much later than the interval means this process was
# suspended (the Mac slept). The world it then sees is mid-catch-up: the price
# sweep about to run, engines about to tick. That pass only notes the wake;
# the next one, an interval later, judges.
_HEALTH_WAKE_SLACK_S = 5 * 60
_HEALTH_RANK = {"ok": 0, "warn": 1, "critical": 2}


def _health_signature(health):
    """{row name: status} for every row that is not ok. Never the detail text:
    ages change on every pass."""
    return {i.get("name"): i.get("status")
            for i in (health.get("engines") or []) + (health.get("jobs") or [])
            if i.get("status") != "ok"}


def _health_watchdog_message(last, health):
    """(title, lines, priority, tag) to push, or None.

    It used to compare only the single `worst` status between passes, so one
    standing problem (an orphaned Sell-now entry, a calendar warning) kept
    `worst` unchanged and silenced every later fault at that level, all
    engines going dark included. Now it pushes when any row is new or worse
    than at the last alert, and says 'recovered' when nothing is left.
    Rows that only improved are remembered without a push."""
    sig = _health_signature(health)
    if not sig:
        if not last:
            return None
        return ("✅ Engine health: recovered",
                ["All engines and daily jobs are current again."], 3, "white_check_mark")
    fresh = {n for n, s in sig.items()
             if _HEALTH_RANK.get(s, 2) > _HEALTH_RANK.get(last.get(n, "ok"), 0)}
    if not fresh:
        return None
    rows = [i for i in (health.get("engines") or []) + (health.get("jobs") or [])
            if i.get("status") != "ok"]
    rows.sort(key=lambda i: i.get("name") not in fresh)
    lines = [("new: " if i.get("name") in fresh else "still: ")
             + f"{i.get('name')}: {i.get('detail') or i.get('status')}" for i in rows]
    worst = health.get("worst") or "warn"
    return (f"🚨 Engine health: {worst}", lines,
            5 if worst == "critical" else 4, "rotating_light")


def _health_watchdog_pass(wd, now_wall):
    """One watchdog pass; returns what it did, for the log and the tests:
    'woke', 'quiet', 'pushed' or 'push-failed'."""
    woke = now_wall - wd["prev_wall"] > _HEALTH_WATCH_INTERVAL_S + _HEALTH_WAKE_SLACK_S
    wd["prev_wall"] = now_wall
    if woke:
        print("[health-watchdog] back after a pause (Mac asleep?) — judging on the next pass")
        return "woke"
    health = _live_health()
    msg = _health_watchdog_message(wd["last"], health)
    sig = _health_signature(health)
    if msg is None:
        wd["last"] = sig
        return "quiet"
    import notify
    title, lines, priority, tag = msg
    notify.queue_message(title, lines, tag=tag, priority=priority)
    sent, failed, _ = notify.flush()
    print(f"[health-watchdog] {title}: {sent} sent, {failed} failed")
    # Remember what was alerted only when nothing FAILED, so a push that could
    # not be delivered (ntfy down, no network) is retried on the next pass. A
    # flush that sent nothing because the sinks are switched off is not a
    # failure: the owner turned them off.
    if failed == 0:
        wd["last"] = sig
        return "pushed"
    return "push-failed"


def _health_watchdog_loop():
    wd = {"last": {}, "prev_wall": time.time()}
    while True:
        time.sleep(_HEALTH_WATCH_INTERVAL_S)
        try:
            _health_watchdog_pass(wd, time.time())
        except Exception as e:                         # noqa: BLE001
            print(f"[health-watchdog] check failed: {e!r}")


# A handful of state files are flat "list of tickers" queues shared with the
# live engines (approvals, forced entries, force-sells). They all read/write the
# same way — one parameterized pair backs them, with named wrappers per file so
# call sites stay self-documenting. Writes go through engine_common's atomic
# writer so a UI write can't corrupt a file the engine is reading concurrently.

def _read_force_sell_file(path):
    data = ec.read_json(path, [])
    return list(data) if isinstance(data, list) else []


def _write_force_sell_file(path, tickers):
    ec.write_json_atomic(path, sorted(set(tickers)), ensure_ascii=False)


# Retired with x-4 (2026-09-03) along with the Live Cross approval flow. These
# two helpers now have NO call sites: the GET route was deleted and POST
# /live-cross-approved answers 410, so the file is not reachable through the app
# by any means and is readable only with `cat`. They are kept as the documented
# shape of that file, not as a supported read path — do not trust an earlier
# version of this comment that implied otherwise.
#
# state/live_cross_approved.json still holds the tickers the owner approved under
# the old flow. Nothing consumes, displays or clears them, which is the third
# clause of the surface-your-gates rule left open on purpose rather than by
# oversight: clearing it means writing state/ from the web process, and showing
# it means a permanent non-ok row on the health banner. If the approval gate is
# ever revived, CLEAR THE FILE FIRST — those approvals predate the current
# strategy version, and a new engine reading them would auto-enter every one of
# them at whatever price happens to be current.
def _read_live_cross_approved():       return _read_force_sell_file(LIVE_CROSS_APPROVED_PATH)
def _write_live_cross_approved(items): _write_force_sell_file(LIVE_CROSS_APPROVED_PATH, items)
def _read_live_approved():             return _read_force_sell_file(LIVE_APPROVED_PATH)
def _write_live_approved(items):       _write_force_sell_file(LIVE_APPROVED_PATH, items)
def _read_live_force_entry():          return _read_force_sell_file(LIVE_FORCE_ENTRY_PATH)
def _write_live_force_entry(items):    _write_force_sell_file(LIVE_FORCE_ENTRY_PATH, items)


def _read_live_limit_orders():
    try:
        with open(LIVE_LIMIT_ORDERS_PATH, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _calendar_events(insref):
    """Corporate-event calendar (dividend ex-dates + earnings/reports) for one
    stock. Cache-first (instant for the ~112 tracked stocks); falls back to a
    live Millistream fetch for anything not in the cache."""
    if not insref:
        return {"events": []}
    try:
        cache = calendar_cache.load_cache()
        evts = (cache.get("events") or {}).get(str(insref))
        if not evts:
            evts = calendar_cache.fetch_calendar(insref, timeout=6)
        return {"events": evts or []}
    except Exception as e:
        return {"events": [], "error": env_loader.scrub(e)}


def _write_live_limit_orders(orders):
    # Atomic, like every other queue file shared with the engines. This one
    # truncated the live file first, and the engine re-reads it mid-run inside
    # consume_limit_orders(): a torn read there parses as "no orders pending"
    # (both readers swallow JSONDecodeError) and the engine then durably wrote
    # that empty dict back over the whole queue.
    ec.write_json_atomic(LIVE_LIMIT_ORDERS_PATH, orders, ensure_ascii=False)


def _read_last_log_run(max_chars=12000):
    """Return the last '=== run' section of live_signals.log, capped to max_chars."""
    return _read_last_log_run_at(LIVE_LOG_PATH, max_chars)


def _read_last_log_run_at(path, max_chars=12000):
    """Generic: return the last '=== run' section of any structured log file."""
    try:
        size = os.path.getsize(path)
        with open(path, 'rb') as f:
            f.seek(max(0, size - max_chars))
            tail = f.read().decode('utf-8', errors='replace')
    except FileNotFoundError:
        return ""
    parts = tail.split("=" * 72)
    if len(parts) >= 3:
        return ("=" * 72) + parts[-2] + ("=" * 72) + parts[-1]
    return tail


def _start_live_run():
    """Kick off live_signals.py in a subprocess. Non-blocking; returns immediately."""
    import subprocess, sys as _sys
    with _live_run_lock:
        if _live_running["running"]:
            return {"started": False, "reason": "already running"}
        _live_running["running"]    = True
        _live_running["started_at"] = time.time()

    def _runner():
        try:
            with open(LIVE_LOG_PATH, 'ab') as log:
                subprocess.run(
                    [_sys.executable, LIVE_SCRIPT_PATH],
                    cwd=BASE_DIR, stdout=log, stderr=log, timeout=120,
                )
        except Exception as e:
            try:
                with open(LIVE_LOG_PATH, 'a', encoding='utf-8') as log:
                    log.write(f"\n[manual /live-run failed: {e}]\n")
            except Exception:
                pass
        finally:
            with _live_run_lock:
                _live_running["running"] = False

    threading.Thread(target=_runner, daemon=True).start()
    return {"started": True}


def _write_paper_trades(trades):
    ec.write_json_atomic(PAPER_TRADES_PATH, trades, ensure_ascii=False)


def _evaluate_paper_trades(trades):
    """Scan open paper trades and fill in exit data from CSV files."""
    now_ms = int(time.time() * 1000)
    T7_MS  = 7 * 24 * 3600 * 1000
    TARGET_MULT = 1.02
    STOP_MULT   = 0.99

    changed = False
    for t in trades:
        if t.get('status') == 'closed':
            continue

        entry_ts    = t['entry_ts']
        entry_price = t['entry_price']
        target      = entry_price * TARGET_MULT
        stop        = entry_price * STOP_MULT
        t7_ts       = entry_ts + T7_MS

        # Read intraday 7d CSV for first-to-hit detection
        rel_path = t.get('rel_path', '')
        stock_dir = os.path.normpath(os.path.join(INST_DIR, rel_path))
        folder = os.path.basename(stock_dir)
        try:
            sep    = folder.index('_')
            cname  = folder[sep + 1:]
            insref = folder[:sep]
        except ValueError:
            continue

        csv7d = os.path.join(stock_dir, f'{cname}_{insref}_7d.csv')
        hist  = os.path.join(stock_dir, f'{cname}_{insref}_History.csv')

        # Scan intraday for first-to-hit
        first_exit = t.get('first_exit')
        exit_ts_target = t.get('exit_ts_target')
        exit_ts_stop   = t.get('exit_ts_stop')

        if first_exit is None and os.path.exists(csv7d):
            try:
                with open(csv7d, newline='', encoding='utf-8') as f:
                    rows = [(int(r[0]), float(r[1])) for r in csv.reader(f) if len(r) >= 2]
                for ts, price in rows:
                    if ts <= entry_ts:
                        continue
                    if exit_ts_target is None and price >= target:
                        exit_ts_target = ts
                    if exit_ts_stop is None and price <= stop:
                        exit_ts_stop = ts
                # Determine which triggered first
                if exit_ts_target and exit_ts_stop:
                    first_exit = 'target' if exit_ts_target <= exit_ts_stop else 'stop'
                elif exit_ts_target:
                    first_exit = 'target'
                elif exit_ts_stop:
                    first_exit = 'stop'
                t['exit_ts_target'] = exit_ts_target
                t['exit_ts_stop']   = exit_ts_stop
                t['first_exit']     = first_exit
                changed = True
            except Exception:
                pass

        # T+7 evaluation — use History CSV (daily close) once T+7 has passed
        if t.get('exit_price_t7') is None and now_ms >= t7_ts:
            price_t7 = None
            if os.path.exists(hist):
                try:
                    with open(hist, newline='', encoding='utf-8') as f:
                        rows = [(int(r[0]), float(r[1])) for r in csv.reader(f) if len(r) >= 2]
                    candidates = [(ts, p) for ts, p in rows if ts >= t7_ts]
                    if candidates:
                        price_t7 = candidates[0][1]
                except Exception:
                    pass
            if price_t7 is None and os.path.exists(csv7d):
                try:
                    with open(csv7d, newline='', encoding='utf-8') as f:
                        rows = [(int(r[0]), float(r[1])) for r in csv.reader(f) if len(r) >= 2]
                    candidates = [(ts, p) for ts, p in rows if ts >= t7_ts]
                    if candidates:
                        price_t7 = candidates[0][1]
                except Exception:
                    pass
            if price_t7 is not None:
                t['exit_price_t7'] = price_t7
                t['exit_ts_t7']    = t7_ts
                if first_exit is None:
                    t['first_exit'] = 'timeout'
                t['status'] = 'closed'
                changed = True

    return changed


MAX_REFRESH_WORKERS = 16   # measured plateau on the intradaychart endpoint

_DEFAULT_SETTINGS = {
    "refresh_interval_s": 30,
    "trades_limit": 25,
    "update_filter": {"types": None, "currencies": None},
    "auto_refresh_enabled": True,
    "auto_refresh_weekend_minutes": 240,
    "auto_refresh_market_minutes": 15,
    "auto_refresh_off_hours_minutes": 60,
    "market_hours_start": 9,
    "market_hours_end": 17,
    "refresh_workers": 10,
    # Trade notifications, sent by the ENGINES (not this server) — one per fill.
    # See lib/notify.py. The ntfy topic is a credential and lives in .env, so it
    # is deliberately absent here: /get-settings is readable by anything that
    # can reach the web app.
    "notifications": {
        "enabled":     True,
        "macos":       True,
        "macos_sound": True,
        "ntfy":        True,
        "ntfy_server": "https://ntfy.sh",
    },
}


# Why the two failure modes are split below: a *missing* settings.json is a
# legitimate first run, but an *unparseable* one used to return the same clean
# defaults with nothing said. The next /settings POST then read those defaults,
# merged one toggle into them and wrote them back — making the loss permanent,
# and silently resetting update_filter to "all instruments", which is a ~62x
# sweep (61k instruments instead of the 987 Equity/SEK ones). So the reason is
# logged and /get-settings reports it.
#
# The loader deliberately does NOT touch the file. It runs on every
# /get-settings poll and inside _auto_refresh_loop, so moving the bad file
# aside from here means a read path destroying its own input: a half-saved
# hand-edit would vanish from state/settings.json, taking update_filter with it
# and reverting lib/notify.py (a separate process reading the same path) to
# all-sinks-on. The bad file is moved aside from the POST path instead, where a
# good one is about to take its place.
_settings_error = {"error": None}

# settings.json is a read-modify-write (load, merge one toggle, write back) and
# the server is threaded, so two overlapping POSTs — the Settings page fires one
# per checkbox — would each merge into the same pre-write file and the second
# would lose the first. write_json_atomic makes each write all-or-nothing; it
# does nothing about lost updates. NOTE: _load_settings() does not take this
# lock (it is a pure read), so it stays callable from inside the locked block.
_settings_lock = threading.Lock()


def _load_settings():
    try:
        with open(SETTINGS_PATH, encoding='utf-8') as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise json.JSONDecodeError("settings.json is not a JSON object", "", 0)
        _settings_error["error"] = None
        return {**_DEFAULT_SETTINGS, **loaded}
    except FileNotFoundError:
        _settings_error["error"] = None
        return dict(_DEFAULT_SETTINGS)
    except json.JSONDecodeError as e:
        _settings_error["error"] = (
            f"settings.json was unreadable ({e}) — serving defaults; "
            "fix or delete state/settings.json, or save from the Settings page "
            "(which keeps the bad file as settings.json.corrupt-<ts>)"
        )
        print(f"[settings] {_settings_error['error']}")
        return dict(_DEFAULT_SETTINGS)


def _allowed_ntfy_origins():
    """The origins the engines may be pointed at for ntfy pushes.

    ntfy.sh, plus one self-hosted server named by NTFY_SERVER in .env — the same
    place the topic itself lives. Deliberately not "any host that parses":
    POST /settings has no authentication and the server binds 0.0.0.0, so
    whatever is stored here is where anything on the LAN or the Tailnet can make
    the engines send NTFY_TOPIC, which IS the credential (see lib/notify.py).
    """
    origins = ["https://ntfy.sh"]
    env = (os.environ.get("NTFY_SERVER") or "").strip().rstrip("/")
    if env:
        origins.append(env)
    return origins


def _validated_ntfy_server(value):
    """Normalised origin if `value` names an allowed ntfy server, else None.

    A startswith("https://") test is not enough on either axis. It accepts any
    host, and it accepts a path: "https://ntfy.sh/mytopic" survives rstrip("/"),
    and _send_ntfy would POST to it — ntfy treats the path as a topic, publishes
    the raw JSON body there and answers 200, so flush() counts it as sent and
    nothing ever reports that the feed moved to a topic embedded in a value
    /get-settings hands to any client.
    """
    parts = urllib.parse.urlsplit(str(value or "").strip())
    if (parts.path not in ("", "/") or parts.query or parts.fragment
            or parts.username or parts.password):
        return None
    origin = f"{parts.scheme}://{parts.netloc}".lower()
    allowed = {o.lower() for o in _allowed_ntfy_origins()}
    return origin if origin in allowed else None

_index_lock          = threading.Lock()
_refresh_status_lock = threading.Lock()
# "finished_at" is the wall-clock time (time.time()) the last full sweep ended,
# however it was started: the scheduler, start-up or the Update All button. The
# scheduler measures its interval from it, so a manual sweep also resets the
# clock instead of being followed by a scheduled one minutes later.
_refresh_all_status  = {"running": False, "done": 0, "total": 0, "skipped": 0,
                        "errors": 0, "errors_sample": [], "message": "",
                        "finished_at": None, "started_at": None, "ok": None,
                        "soft": 0, "soft_sample": []}
_backfill_status     = {"running": False, "done": 0, "total": 0, "fetched": 0, "skipped": 0, "errors": 0, "message": ""}
# "scoped" tells the Settings page that this server's lookup jobs ask only about
# instruments in scope. Pages are read from disk on every request but this
# process is not reloaded, so a page newer than the server it talks to is normal
# right after an update. Without the marker the page refuses to start a job
# that, on a server from before 0.30.2, asks about every one of ~57,000 rows.
_isin_status         = {"running": False, "done": 0, "total": 0, "updated": 0, "failed": 0, "elapsed_s": 0, "message": "", "scoped": True}
_list_status         = {"running": False, "done": 0, "total": 0, "updated": 0, "failed": 0, "skipped": 0, "elapsed_s": 0, "message": "", "scoped": True}


def _scan_currencies():
    currencies = set()
    if not os.path.isdir(INST_DIR):
        return []
    for inst_type in os.listdir(INST_DIR):
        type_dir = os.path.join(INST_DIR, inst_type)
        if not os.path.isdir(type_dir):
            continue
        for currency in os.listdir(type_dir):
            if os.path.isdir(os.path.join(type_dir, currency)):
                currencies.add(currency)
    return sorted(currencies)


def _scan_all_stocks():
    stocks = []
    if not os.path.isdir(INST_DIR):
        return stocks
    for inst_type in sorted(os.listdir(INST_DIR)):
        type_dir = os.path.join(INST_DIR, inst_type)
        if not os.path.isdir(type_dir):
            continue
        for currency in sorted(os.listdir(type_dir)):
            currency_dir = os.path.join(type_dir, currency)
            if not os.path.isdir(currency_dir):
                continue
            for folder in sorted(os.listdir(currency_dir)):
                stock_dir = os.path.join(currency_dir, folder)
                if not os.path.isdir(stock_dir):
                    continue
                if not any(f.endswith('.csv') for f in os.listdir(stock_dir)):
                    continue
                sep = folder.find('_')
                if sep < 0:
                    continue
                try:
                    insref = int(folder[:sep])
                except ValueError:
                    continue
                stocks.append({
                    "insref":   insref,
                    "name":     folder[sep + 1:],
                    "type":     inst_type,
                    "currency": currency,
                    "path":     f"{inst_type}/{currency}/{folder}",
                })
    return stocks


def _filter_label(update_filter):
    """Human-readable description of an update_filter, for log lines."""
    if not isinstance(update_filter, dict):
        return "all instruments"
    parts = [", ".join(update_filter[k]) for k in ("types", "currencies")
             if update_filter.get(k)]
    return " / ".join(parts) if parts else "all instruments"


def _refresh_worker_count():
    """How many stocks to fetch concurrently, clamped to a measured-safe range.

    Millistream tolerates this comfortably — no rate-limit headers, and no 429s
    or latency decay observed up to 24 concurrent. Throughput on the heavier
    intradaychart endpoint plateaus around 16 and regresses past it, hence the
    cap. The default matches live_signals.LIVE_FETCH_WORKERS, which has run at
    10 in production since May.
    """
    try:
        n = int(_load_settings().get("refresh_workers", 10))
    except (TypeError, ValueError):
        n = 10
    return max(1, min(MAX_REFRESH_WORKERS, n))


# ── delisted-instrument skip list ────────────────────────────────────────────
# About a third of the full universe answers fetch_stock with a permanent
# `HTTP 403 {}`: expired warrants, certificates and derivatives (they expire on
# a rolling basis, and the universe was last scraped 2026-05-27), plus the odd
# delisted share. Every full sweep spent ~19k requests collecting those
# refusals, which costs time and is the kind of traffic that gets an IP blocked.
#
# The 403 itself proves nothing: an expired token gets the byte-identical
# `403 {}`. So a sweep run during a token expiry or an IP block must not be able
# to blacklist healthy instruments, which is what the two rules are for:
#   * a 403 only counts if Millistream served some instrument AFTER it in the
#     same sweep, proving our own access still worked (see _do_refresh_all);
#   * an instrument is skipped only once counted 403s are at least
#     _DEAD_CONFIRM_S apart with no successful fetch in between, because any
#     success deletes its entry.
# A skipped instrument is re-checked after _DEAD_RECHECK_DAYS, doubling per
# failed re-check up to _DEAD_RECHECK_MAX_DAYS, jittered so ~19k entries marked
# in one sweep don't all come due in the same later one. Any successful fetch
# (a re-check, or a stock page's manual refresh) takes it off the list.
_DEAD_CONFIRM_S        = 12 * 3600
_DEAD_RECHECK_DAYS     = 7
_DEAD_RECHECK_MAX_DAYS = 28
_dead_lock  = threading.Lock()
_dead_cache = {"mtime": None, "keys": frozenset()}


def _load_dead():
    """{insref_str: entry} from dead_instruments.json, or {} if absent.

    The file is a derived cache, so an unreadable one is logged and treated as
    empty: the cost is one confirmation cycle of re-learning, not lost data.
    """
    try:
        with open(DEAD_INSTRUMENTS_PATH, encoding='utf-8') as f:
            dead = json.load(f)
        if isinstance(dead, dict):
            return dead
        print(f"[dead] {DEAD_INSTRUMENTS_PATH} is not a JSON object — starting a fresh list")
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError) as e:
        print(f"[dead] {DEAD_INSTRUMENTS_PATH} is unreadable ({e}) — starting a fresh list")
    return {}


def _save_dead(dead):
    ec.write_json_atomic(DEAD_INSTRUMENTS_PATH, dead, ensure_ascii=False, indent=None)


def _parse_utc(ts):
    """Aware datetime from an ISO string, or None. A naive one (a hand edit) is
    read as UTC, since comparing it with an aware one would raise mid-sweep."""
    import datetime as _dt
    try:
        parsed = _dt.datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_dt.timezone.utc)


def _dead_skipping(entry, now):
    """True while a confirmed-dead entry's re-check is still in the future. A
    malformed entry is fetched, and that fetch's outcome rewrites it."""
    if not entry or not entry.get("dead_since"):
        return False
    recheck_at = _parse_utc(entry.get("recheck_at"))
    return recheck_at is not None and recheck_at > now


def _next_recheck(now, rechecks):
    import datetime as _dt
    days = min(_DEAD_RECHECK_DAYS * 2 ** rechecks, _DEAD_RECHECK_MAX_DAYS)
    return (now + _dt.timedelta(days=days * random.uniform(1.0, 1.25))).isoformat(timespec="seconds")


def _record_dead_outcomes(forbidden, last_ok_seq, ok_insrefs, by_insref, on_disk):
    """Fold one sweep's fetch outcomes into dead_instruments.json.

    forbidden    {insref: seq} for fetch_stock calls answered 403, where seq is
                 the order the call completed in
    last_ok_seq  completion seq of the sweep's last successful fetch (-1: none)
    ok_insrefs   every insref fetched successfully
    by_insref    {insref: stock} for the instruments the sweep fetched
    on_disk      every insref on disk; entries for anything else are pruned

    Re-reads the file under _dead_lock instead of reusing the sweep's start-time
    snapshot, so a "Re-check all" pressed mid-sweep survives this write.
    Returns {"marked", "revived", "unvouched"} for the status message.
    """
    import datetime as _dt
    now     = _dt.datetime.now(_dt.timezone.utc)
    now_s   = now.isoformat(timespec="seconds")
    confirm = _dt.timedelta(seconds=_DEAD_CONFIRM_S)
    marked = revived = unvouched = 0
    with _dead_lock:
        dead    = _load_dead()
        changed = False
        # An empty scan means the instrument folders were unreadable, not that
        # every instrument is gone, so it must not wipe the list.
        stale = [k for k in dead if not k.isdigit() or int(k) not in on_disk] if on_disk else []
        for key in stale:
            del dead[key]
            changed = True
        for insref in ok_insrefs:
            entry = dead.pop(str(insref), None)
            if entry is not None:
                changed = True
                revived += bool(entry.get("dead_since"))
        for insref, seq in forbidden.items():
            if seq > last_ok_seq:
                unvouched += 1      # nothing succeeded after it: our own access may have failed
                continue
            stock = by_insref[insref]
            entry = dead.get(str(insref)) or {
                "name": stock["name"], "type": stock["type"], "currency": stock["currency"],
                "first_403": now_s, "strikes": 0,
                "dead_since": None, "recheck_at": None, "rechecks": 0,
            }
            entry["strikes"]  = entry.get("strikes", 0) + 1
            entry["last_403"] = now_s
            if entry.get("dead_since"):
                # Only a due re-check is ever fetched, and it is still 403.
                entry["rechecks"]   = entry.get("rechecks", 0) + 1
                entry["recheck_at"] = _next_recheck(now, entry["rechecks"])
            else:
                first = _parse_utc(entry.get("first_403"))
                if first is None:
                    entry["first_403"] = now_s          # unreadable: restart the clock
                elif now - first >= confirm:
                    entry["dead_since"] = now_s
                    entry["recheck_at"] = _next_recheck(now, 0)
                    marked += 1
            dead[str(insref)] = entry
            changed = True
        if changed:
            _save_dead(dead)
    return {"marked": marked, "revived": revived, "unvouched": unvouched}


def _dead_listed(insref):
    """Cheap membership test for /refresh, which every open stock page polls
    every 30 s. The key set is re-read only when the file has changed."""
    try:
        mtime = os.path.getmtime(DEAD_INSTRUMENTS_PATH)
    except OSError:
        return False
    if _dead_cache["mtime"] != mtime:
        _dead_cache["keys"]  = frozenset(_load_dead())
        _dead_cache["mtime"] = mtime
    return str(insref) in _dead_cache["keys"]


def _dead_revive(insref):
    """Take insref off the list after it was fetched successfully outside a sweep.

    Best effort and never raises: its caller swallows exceptions, so a failed
    write here would otherwise silently cost the refresh its CSV update."""
    try:
        if not _dead_listed(insref):
            return
        with _dead_lock:
            dead = _load_dead()
            if dead.pop(str(insref), None) is not None:
                _save_dead(dead)
                print(f"[dead] {insref} fetched OK — removed from the delisted skip list")
    except Exception as e:
        print(f"[dead] could not take {insref} off the delisted list: {e!r}")


def _do_refresh_all(update_filter=None):
    # The whole body sits inside try/finally because the running flag used to be
    # cleared only in the executor's finally: a raise from _scan_all_stocks() or
    # from the index write above it pinned "running" True until a restart, and
    # every later /refresh-all answered "already running" with no reason kept
    # anywhere. The status dict now also carries how the sweep ENDED, not just
    # how far it got.
    _refresh_all_status.update({"errors": 0, "errors_sample": [], "skipped": 0,
                                "soft": 0, "soft_sample": [],
                                "message": "Running…", "started_at": time.time(),
                                "ok": None})
    try:
        import datetime as _dt
        # Always scan the directory so every stock with CSV data is included,
        # regardless of what the index file currently knows about.
        stocks = _scan_all_stocks()
        with _index_lock:
            ec.write_json_atomic(INDEX_PATH, stocks, ensure_ascii=False, indent=None)
        on_disk = {s["insref"] for s in stocks}
        if isinstance(update_filter, dict):
            type_filter = update_filter.get("types")
            curr_filter = update_filter.get("currencies")
            if type_filter is not None:
                stocks = [s for s in stocks if s["type"] in type_filter]
            if curr_filter is not None:
                stocks = [s for s in stocks if s["currency"] in curr_filter]

        # Instruments on the delisted skip list are not requested at all; see
        # _DEAD_CONFIRM_S for how one gets on it and how it comes back off.
        now      = _dt.datetime.now(_dt.timezone.utc)
        dead     = _load_dead()
        skip     = {s["insref"] for s in stocks if _dead_skipping(dead.get(str(s["insref"])), now)}
        to_fetch = [s for s in stocks if s["insref"] not in skip]
        _refresh_all_status["total"]   = len(stocks)
        _refresh_all_status["skipped"] = len(skip)
        _refresh_all_status["done"]    = len(skip)

        # Names are accumulated and written once at the end. upsert_name_csv rewrites
        # the whole ~2 MB stock_names.csv per call while holding a global lock, which
        # was ~47% of a full sweep's wall clock and would serialise every worker.
        pending_names = {}
        names_lock    = threading.Lock()
        done_lock     = threading.Lock()

        # Completion order of every fetch_stock call, for the rule that a 403
        # only counts if a fetch succeeded after it.
        fetch_seq  = [0]
        last_ok    = {"seq": -1, "insref": None}
        forbidden  = {}
        ok_insrefs = set()

        def note_fetch(insref, ok):
            with done_lock:
                fetch_seq[0] += 1
                if ok:
                    last_ok.update(seq=fetch_seq[0], insref=insref)
                    ok_insrefs.add(insref)
                else:
                    forbidden[insref] = fetch_seq[0]

        def refresh_one(stock):
            err = None
            soft = None
            try:
                stock_dir = os.path.normpath(os.path.join(INST_DIR, stock["path"]))
                if stock_dir.startswith(INST_DIR):
                    try:
                        _, _, rows, raw_name = webScrapper.fetch_stock(stock["insref"])
                    except urllib.error.HTTPError as e:
                        if e.code == 403:
                            note_fetch(stock["insref"], ok=False)
                        raise
                    note_fetch(stock["insref"], ok=True)
                    with names_lock:
                        pending_names[stock["insref"]] = raw_name
                    wrote = webScrapper.update_csvs(
                        stock["name"], stock["insref"], rows,
                        output_dir=stock_dir, rel_path=stock["path"],
                        inst_type=stock["type"], currency=stock["currency"],
                        display_name=raw_name,
                    )
                    hist = infoScrapper.sync_history(
                        stock["name"], stock["insref"], output_dir=stock_dir
                    )
                    # Neither raises when it writes nothing: update_csvs returns
                    # False for a reply that parsed to no rows, sync_history a
                    # reason ending in 'failed'. Both used to count as success,
                    # so a sweep that wrote nothing read 'no errors'.
                    misses = []
                    if wrote is False:
                        misses.append("prices parsed to no rows")
                    reason = hist.get("reason") if isinstance(hist, dict) else ""
                    if isinstance(reason, str) and reason.endswith("failed"):
                        misses.append(f"daily history {reason}")
                    if misses:
                        soft = f"{stock['name']}: " + ", ".join(misses)
            except Exception as e:
                # This was a bare `except Exception: pass` with the done counter
                # ticking regardless, so a sweep in which every fetch raised (an
                # expired token, DNS, a Millistream 503) still reported
                # total/total complete — and the three engines went on trading
                # against price history that had quietly stopped advancing.
                err = f"{stock['name']}: {e!r}"
            with done_lock:
                _refresh_all_status["done"] += 1
                if soft and not err:
                    _refresh_all_status["soft"] += 1
                    if len(_refresh_all_status["soft_sample"]) < 5:
                        _refresh_all_status["soft_sample"].append(soft)
                if err:
                    _refresh_all_status["errors"] += 1
                    if len(_refresh_all_status["errors_sample"]) < 5:
                        _refresh_all_status["errors_sample"].append(err)

        workers      = _refresh_worker_count()
        dead_summary = None
        try:
            if workers > 1 and len(to_fetch) > 1:
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    list(ex.map(refresh_one, to_fetch))
            else:
                for stock in to_fetch:
                    refresh_one(stock)
            # 403s that completed after the last success have nothing vouching
            # for them. The sweep order is sorted, so that is the same tail
            # every time, and those instruments could never be confirmed. One
            # re-fetch of a stock that just worked settles it either way; if it
            # fails too, our access broke mid-sweep and they stay uncounted.
            if last_ok["insref"] is not None and any(
                    seq > last_ok["seq"] for seq in forbidden.values()):
                try:
                    webScrapper.fetch_stock(last_ok["insref"])
                    note_fetch(last_ok["insref"], ok=True)
                except Exception:
                    pass
        finally:
            # Flush names even if the sweep was cut short, so the work isn't lost.
            if pending_names:
                webScrapper.upsert_names_bulk(pending_names.items())
            try:
                dead_summary = _record_dead_outcomes(
                    forbidden, last_ok["seq"], ok_insrefs,
                    {s["insref"]: s for s in to_fetch}, on_disk)
            except Exception as e:
                print(f"[dead] could not update {DEAD_INSTRUMENTS_PATH}: {e!r}")

        total   = _refresh_all_status["total"]
        skipped = _refresh_all_status["skipped"]
        fetched = total - skipped
        errs    = _refresh_all_status["errors"]
        sample  = "; ".join(_refresh_all_status["errors_sample"])
        soft    = _refresh_all_status.get("soft") or 0
        notes   = []
        if soft:
            notes.append(f"{soft} wrote nothing ("
                         + "; ".join(_refresh_all_status.get("soft_sample") or []) + ")")
        if skipped:
            notes.append(f"{skipped} skipped as delisted")
        if dead_summary and dead_summary["marked"]:
            notes.append(f"{dead_summary['marked']} newly added to the delisted list")
        if dead_summary and dead_summary["revived"]:
            notes.append(f"{dead_summary['revived']} taken off the delisted list")
        if dead_summary and dead_summary["unvouched"]:
            notes.append(f"{dead_summary['unvouched']} 403s not counted towards the delisted "
                         f"list (no fetch succeeded after them)")
        extra = (" — " + "; ".join(notes)) if notes else ""
        if total == 0:
            _refresh_all_status["message"] = (
                f"FAILED — the update filter matched no instruments "
                f"({_filter_label(update_filter)}); nothing was refreshed")
        elif fetched == 0:
            _refresh_all_status["message"] = (
                f"Completed — all {total} instruments are on the delisted list; "
                f"nothing was fetched")
        elif errs >= fetched:
            _refresh_all_status["message"] = (
                f"FAILED — all {fetched} fetches raised; no price data was updated{extra}. {sample}")
        elif errs:
            _refresh_all_status["message"] = f"Completed with {errs} of {fetched} failing{extra}. {sample}"
        else:
            _refresh_all_status["message"] = (
                f"Completed — {fetched} instruments, no errors{extra}" if not soft
                else f"Completed — {fetched} instruments{extra}")
        print(f"[refresh] {_refresh_all_status['message']}")
    except Exception as e:
        import traceback
        _refresh_all_status["message"] = f"FAILED — {e!r}"
        print(f"[refresh] sweep aborted before it could run: {e!r}")
        traceback.print_exc()
    finally:
        _refresh_all_status["running"] = False
        _refresh_all_status["finished_at"] = time.time()
        # Read by the 'Price sweep' health row: every way the sweep can fail
        # outright writes a message starting with FAILED.
        _refresh_all_status["ok"] = not str(_refresh_all_status.get("message") or "").startswith("FAILED")
        with _dashboard_cache_lock:
            _dashboard_cache.clear()

def _do_backfill():
    stocks = _scan_all_stocks()
    _backfill_status.update({
        "running": True, "done": 0, "total": len(stocks),
        "fetched": 0, "skipped": 0, "errors": 0, "message": "Running…",
    })
    for stock in stocks:
        insref    = stock["insref"]
        name      = stock["name"]
        stock_dir = os.path.normpath(os.path.join(INST_DIR, stock["path"]))
        hist_path = os.path.join(stock_dir, f"{name}_{insref}_History.csv")
        if os.path.exists(hist_path):
            _backfill_status["skipped"] += 1
        else:
            try:
                rows = infoScrapper.fetch_history(insref)
                if isinstance(rows, list) and rows:
                    infoScrapper.update_history_csv(name, insref, rows, output_dir=stock_dir)
                    _backfill_status["fetched"] += 1
                else:
                    _backfill_status["errors"] += 1
            except Exception:
                _backfill_status["errors"] += 1
        _backfill_status["done"] += 1
    _backfill_status["running"] = False
    _backfill_status["message"] = (
        f"Done — {_backfill_status['fetched']} fetched, "
        f"{_backfill_status['skipped']} already existed, "
        f"{_backfill_status['errors']} errors."
    )


_CANONICAL_LISTS = {"large cap", "mid cap", "small cap", "first north", "spotlight"}

# "Update Market Lists" and "Update ISINs" cost one Millistream request per
# instrument they ask about. They used to ask about every row of stock_names.csv
# that lacked the field (about 57,800 of 59,000 rows for lists, 57,400 for ISINs)
# on every click, and remembered nothing, so the next click repeated all of them.
# Now they ask only about instruments that are on disk, inside the configured
# update filter and not confirmed delisted, and a clean "there is none" answer
# is remembered here so that instrument is not asked again for a month.
LOOKUP_CHECKS_PATH   = os.path.join(STATE_DIR, "lookup_checks.json")
_LOOKUP_RECHECK_DAYS = 30
_LOOKUP_PAUSE_S      = 0.1          # between requests; never faster than before
_LOOKUP_FLUSH_EVERY  = 50           # answers between saves, so a restart mid-run keeps them
_lookup_checks_lock  = threading.Lock()


def _load_lookup_checks():
    """{"list": {insref: "YYYY-MM-DD"}, "isin": {...}}: the day each instrument
    last answered "none". A missing or unreadable file only costs re-asking."""
    data = ec.read_json(LOOKUP_CHECKS_PATH, {})
    if not isinstance(data, dict):
        data = {}
    for kind in ("list", "isin"):
        if not isinstance(data.get(kind), dict):
            data[kind] = {}
    return data


def _save_lookup_checks(kind, entries):
    """Write one kind's answers, leaving the other kind's as they are on disk
    now. The two jobs can run at the same time and each holds its own
    start-of-run copy of the file; writing that whole copy back would erase
    everything the other job had learned. True when saved."""
    try:
        with _lookup_checks_lock:
            data = _load_lookup_checks()
            data[kind] = entries
            ec.write_json_atomic(LOOKUP_CHECKS_PATH, data, indent=None)
        return True
    except OSError as e:
        print(f"[lookup] could not save {LOOKUP_CHECKS_PATH} ({e})")
        return False


def _lookup_candidates(names, kind, checks):
    """([(insref, name, isin)] worth one request each, {reason: count left out}).

    Scope is the instruments on disk that the update filter covers, which is
    what the sweep refreshes. For "list" it is narrowed to Equity whatever the
    filter says: only shares sit on a cap tier, First North or Spotlight."""
    import datetime as _dt
    uf = _load_settings().get("update_filter")
    type_filter = uf.get("types") if isinstance(uf, dict) else None
    curr_filter = uf.get("currencies") if isinstance(uf, dict) else None
    dead   = _load_dead()
    now    = _dt.datetime.now(_dt.timezone.utc)
    cutoff = (_dt.date.today() - _dt.timedelta(days=_LOOKUP_RECHECK_DAYS)).isoformat()
    seen   = checks[kind]
    todo, left_out = [], {"out_of_scope": 0, "has_value": 0, "dead": 0, "checked_recently": 0}
    for s in _scan_all_stocks():
        insref = s["insref"]
        row = names.get(insref)
        if (row is None
                or (kind == "list" and s["type"] != "Equity")
                or (type_filter is not None and s["type"] not in type_filter)
                or (curr_filter is not None and s["currency"] not in curr_filter)):
            left_out["out_of_scope"] += 1
            continue
        name, isin, mlist = row
        if (mlist.lower() in _CANONICAL_LISTS) if kind == "list" else bool(isin):
            left_out["has_value"] += 1
        elif _dead_skipping(dead.get(str(insref)), now):
            left_out["dead"] += 1
        elif str(seen.get(str(insref), "")) >= cutoff:
            left_out["checked_recently"] += 1
        else:
            todo.append((insref, name, isin))
    return todo, left_out


def _run_lookup(kind, status, fetch, store):
    """Shared body of the two jobs. `fetch(insref)` returns the value, "" when
    Millistream answered that there is none, and None when the request failed;
    `store(insref, name, isin, value)` writes a found value."""
    t0 = time.time()
    none_label = {"list": "on no list", "isin": "have no ISIN"}[kind]
    checks, dirty = None, False
    try:
        names  = _load_names()
        checks = _load_lookup_checks()
        todo, left_out = _lookup_candidates(names, kind, checks)
        status.update({
            "running": True, "done": 0, "total": len(todo), "updated": 0, "failed": 0,
            "skipped": sum(left_out.values()), "elapsed_s": 0, "message": "Running…",
        })
        none_found = 0
        today = time.strftime("%Y-%m-%d")
        for insref, name, isin in todo:
            try:
                value = fetch(insref)
                if value:
                    store(insref, name, isin, value)
                    status["updated"] += 1
                    dirty = (checks[kind].pop(str(insref), None) is not None) or dirty
                elif value is None:
                    status["failed"] += 1               # could not ask: ask again next time
                else:
                    none_found += 1
                    checks[kind][str(insref)] = today   # asked and answered: remember it
                    dirty = True
            except Exception:
                status["failed"] += 1
            status["done"] += 1
            if dirty and status["done"] % _LOOKUP_FLUSH_EVERY == 0:
                dirty = not _save_lookup_checks(kind, checks[kind])
            time.sleep(_LOOKUP_PAUSE_S)
        status["message"] = (
            f"{status['updated']} updated, {none_found} {none_label}, "
            f"{status['failed']} failed. Not asked: {left_out['has_value']} already set, "
            f"{left_out['checked_recently']} checked in the last {_LOOKUP_RECHECK_DAYS} days, "
            f"{left_out['dead']} delisted."
        )
    except Exception as e:
        status["failed"] = max(status.get("failed", 0), 1)
        status["message"] = f"Stopped: {type(e).__name__}: {env_loader.scrub(e)}"
    finally:
        if dirty and checks is not None:
            _save_lookup_checks(kind, checks[kind])
        status["running"]   = False
        status["elapsed_s"] = round(time.time() - t0)


def _do_update_lists():
    _run_lookup("list", _list_status, infoScrapper.fetch_list,
                lambda insref, name, isin, value: webScrapper.upsert_name_csv(insref, name, isin, value))


def _do_update_isins():
    _run_lookup("isin", _isin_status, webScrapper._fetch_isin,
                lambda insref, name, isin, value: webScrapper.upsert_name_csv(insref, name, value))


def _read_market_context():
    """Return list of {name, price, dod_pct, last_ts_ms} for all MARKET_INDICES."""
    import datetime as _dt
    _UTC = _dt.timezone.utc
    results = []
    for idx in MARKET_INDICES:
        csv_path = os.path.join(INST_DIR, idx["path"], idx["fname"])
        rows = []
        try:
            with open(csv_path, newline='', encoding='utf-8') as f:
                for row in csv.reader(f):
                    try:
                        rows.append((float(row[0]), float(row[1])))
                    except (ValueError, IndexError):
                        pass
        except OSError:
            pass
        if not rows:
            results.append({"name": idx["name"], "price": None, "dod_pct": None, "last_ts_ms": None})
            continue
        last_ts, last_price = rows[-1]
        last_date  = _dt.datetime.fromtimestamp(last_ts / 1000, tz=_UTC).date()
        prev_rows  = [(ts, p) for ts, p in rows if _dt.datetime.fromtimestamp(ts / 1000, tz=_UTC).date() < last_date]
        prev_close = prev_rows[-1][1] if prev_rows else rows[0][1]
        dod_pct    = (last_price - prev_close) / prev_close * 100 if prev_close else 0
        results.append({
            "name":       idx["name"],
            "price":      last_price,
            "dod_pct":    round(dod_pct, 2),
            "last_ts_ms": last_ts,
        })
    return results


def _do_refresh_indices():
    for idx in MARKET_INDICES:
        parts = idx["path"].strip("/").split("/")
        if len(parts) != 3:
            continue
        inst_type, currency, folder = parts
        stock_dir = os.path.normpath(os.path.join(INST_DIR, idx["path"]))
        if not stock_dir.startswith(INST_DIR):
            continue
        try:
            sep    = folder.index("_")
            insref = int(folder[:sep])
            name   = folder[sep + 1:]
            threading.Thread(
                target=_do_refresh_one,
                args=(idx["path"], inst_type, currency, stock_dir, insref, name),
                daemon=True,
            ).start()
        except (ValueError, AttributeError):
            pass


def _do_refresh_one(rel_path, inst_type, currency, stock_dir, insref, name):
    """Fetch one instrument's prints and write its CSVs. True when it worked."""
    try:
        _, _, rows, raw_name = webScrapper.fetch_stock(insref)
        _dead_revive(insref)
        webScrapper.update_csvs(name, insref, rows, output_dir=stock_dir,
                                rel_path=rel_path, inst_type=inst_type, currency=currency,
                                display_name=raw_name)
        webScrapper.upsert_name_csv(insref, raw_name)     # writes only if the row changed
        # No index upsert here any more: state/stock_index.json has no reader,
        # and rewriting its 9.6 MB on every stock-page poll was pure waste. The
        # full sweep still rebuilds it once per run.
        with _dashboard_cache_lock:
            _dashboard_cache.clear()
        return True
    except Exception:
        return False


STATIC = {
    "/style.css":          ("text/css; charset=utf-8",          "web/style.css"),
    "/stock_page.js":      ("text/javascript; charset=utf-8",   "web/stock_page.js"),
    "/pattern_engine.js":  ("text/javascript; charset=utf-8",   "web/patternEngine.js"),
    "/nav.js":             ("text/javascript; charset=utf-8",   "web/nav.js"),
    "/live_common.js":     ("text/javascript; charset=utf-8",   "web/live_common.js"),
    "/live_widget.js":     ("text/javascript; charset=utf-8",   "web/live_widget.js"),
    "/":               ("text/html; charset=utf-8",          "web/dashboard.html"),
    "/scrape":         ("text/html; charset=utf-8",          "web/index.html"),
    "/browse":         ("text/html; charset=utf-8",          "web/browse.html"),
    "/stocksearch":    ("text/html; charset=utf-8",          "web/stocksearch.html"),
    "/settings":       ("text/html; charset=utf-8",          "web/settings.html"),
    "/help":           ("text/html; charset=utf-8",          "web/help.html"),
    "/live":           ("text/html; charset=utf-8",          "web/live_overview.html"),
    "/live-overview":  ("text/html; charset=utf-8",          "web/live_overview.html"),
    "/live-signals":   ("text/html; charset=utf-8",          "web/live_signals.html"),
    "/live-patterns":  ("text/html; charset=utf-8",          "web/live_patterns.html"),
    "/live-cross":     ("text/html; charset=utf-8",          "web/live_cross.html"),
    "/live-breakout":  ("text/html; charset=utf-8",          "web/live_breakout.html"),
    "/ohlc-capture":   ("text/html; charset=utf-8",          "web/ohlc_capture.html"),
    "/changelog":      ("text/html; charset=utf-8",          "web/changelog.html"),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/status":
            self._json(webController.status)
        elif parsed.path == "/scrape-history":
            try:
                with open(HISTORY_PATH, encoding='utf-8') as f:
                    self._json(json.load(f))
            except (FileNotFoundError, json.JSONDecodeError):
                self._json([])
        elif parsed.path == "/refresh-all-status":
            self._json(_refresh_all_status)
        elif parsed.path == "/dead-instruments":
            self._dead_instruments()
        elif parsed.path == "/backfill-history-status":
            self._json(_backfill_status)
        elif parsed.path == "/update-isins-status":
            self._json(_isin_status)
        elif parsed.path == "/update-lists-status":
            self._json(_list_status)
        elif parsed.path == "/market-context":
            self._json(_read_market_context())
        elif parsed.path == "/dashboard-data":
            params = urllib.parse.parse_qs(parsed.query)
            self._dashboard_data(params.get("mode", [""])[0])
        elif parsed.path == "/search":
            params = urllib.parse.parse_qs(parsed.query)
            self._search(params.get("q", [""])[0])
        elif parsed.path == "/view":
            params = urllib.parse.parse_qs(parsed.query)
            self._stock_page(params.get("path", [""])[0])
        elif parsed.path == "/csv":
            params = urllib.parse.parse_qs(parsed.query)
            self._csv(params.get("path", [""])[0])
        elif parsed.path == "/csv-span":
            params = urllib.parse.parse_qs(parsed.query)
            self._csv_span(params.get("path", [""])[0])
        elif parsed.path == "/ls":
            params = urllib.parse.parse_qs(parsed.query)
            self._ls(params.get("path", [""])[0])
        elif parsed.path == "/get-settings":
            # settings_error is present only when the file on disk was
            # unreadable, so the page can say "these are defaults, not yours"
            # instead of presenting defaults as the saved config.
            payload = _load_settings()
            if _settings_error["error"]:
                payload = {**payload, "settings_error": _settings_error["error"]}
            self._json(payload)
        elif parsed.path == "/notify-status":
            # Which sinks are actually live, including whether .env carries a
            # topic — never the topic itself.
            try:
                import notify
                self._json(notify.status())
            except Exception as e:                     # noqa: BLE001
                self._json({"error": str(e)})
        elif parsed.path == "/instrument-types":
            self._json(webController.insttype_list)
        elif parsed.path == "/currencies":
            self._json(_scan_currencies())
        elif parsed.path == "/watchlist":
            with _watchlist_lock:
                self._json(_read_watchlist())
        elif parsed.path == "/alerts":
            with _alerts_lock:
                self._json(_read_alerts())
        elif parsed.path in ("/recommendations", "/quote", "/orderbook", "/news",
                             "/calendar", "/trades"):
            # Each of these splices `insref` into a Millistream URL next to the
            # token, so it is validated here, once, before any fetcher runs.
            insref = self._insref_arg(parsed)
            if insref is None:
                return                                  # 400 already sent
            if parsed.path == "/calendar":
                self._json(_calendar_events(insref))
            elif not insref:
                self._json({"error": "missing insref"})
            elif parsed.path == "/recommendations":
                self._json(infoScrapper.fetch_recommendations(insref))
            elif parsed.path == "/quote":
                self._json(infoScrapper.fetch_quote(insref))
            elif parsed.path == "/orderbook":
                self._json(infoScrapper.fetch_orderbook(insref))
            elif parsed.path == "/news":
                self._json(newsScrapper.fetch_news(insref))
            else:                                       # /trades
                limit = urllib.parse.parse_qs(parsed.query).get("limit", ["1000"])[0]
                try:
                    limit = max(1, min(1000, int(limit)))
                except ValueError:
                    limit = 1000
                self._json(tradesScrapper.fetch_trades(insref, limit=limit))
        elif parsed.path == "/paper-trades":
            with _paper_trades_lock:
                trades = _read_paper_trades()
                changed = _evaluate_paper_trades(trades)
                if changed:
                    _write_paper_trades(trades)
            self._json(trades)
        elif parsed.path == "/live-portfolio":
            self._json(_shown(_read_live_portfolio()))
        elif parsed.path == "/live-tiers":
            self._json(_live_tier_map())
        elif parsed.path == "/live-sectors":
            # {ticker: sector} from stock_names.csv col 5 (scripts/tag_sectors.py).
            # Mirrors /live-tiers: mtime-cached in engine_common, keyed by the
            # display name the live pages already render. Informational — no
            # engine reads it to gate an entry.
            self._json(ec.sector_map())
        elif parsed.path == "/live-health":
            self._json(_live_health())
        elif parsed.path == "/changelog-data":
            self._json(_changelog_data())
        elif parsed.path == "/version":
            self._json({"app_version": V.app_version(),
                        "strategy_versions": (V.ledger() or {}).get("strategy_versions") or {}})
        elif parsed.path == "/live-approved":
            with _live_approved_lock:
                self._json(_read_live_approved())
        elif parsed.path == "/live-force-entry":
            with _live_force_entry_lock:
                self._json(_read_live_force_entry())
        elif parsed.path == "/live-force-sell":
            with _live_force_sell_lock:
                self._json(_read_force_sell_file(LIVE_FORCE_SELL_PATH))
        elif parsed.path == "/live-limit-orders":
            with _live_limit_orders_lock:
                self._json(_read_live_limit_orders())
        elif parsed.path == "/live-patterns-force-sell":
            with _live_patterns_force_sell_lock:
                self._json(_read_force_sell_file(LIVE_PATTERNS_FORCE_SELL_PATH))
        elif parsed.path == "/ohlc-status":
            self._json(ohlc_capture.ohlc_status())
        elif parsed.path == "/live-patterns-portfolio":
            self._json(_shown(_read_live_patterns_portfolio()))
        elif parsed.path == "/live-patterns-log":
            self._json({"text": _read_last_log_run_at(LIVE_PATTERNS_LOG_PATH)})
        elif parsed.path == "/live-cross-portfolio":
            self._json(_shown(_read_live_cross_portfolio()))
        elif parsed.path == "/live-cross-force-sell":
            with _live_cross_force_sell_lock:
                self._json(_read_force_sell_file(LIVE_CROSS_FORCE_SELL_PATH))
        elif parsed.path == "/live-cross-log":
            self._json({"text": _read_last_log_run_at(LIVE_CROSS_LOG_PATH)})
        elif parsed.path == "/live-breakout-portfolio":
            self._json(_shown(_read_live_breakout_portfolio()))
        elif parsed.path == "/live-breakout-force-sell":
            with _live_breakout_force_sell_lock:
                self._json(_read_force_sell_file(LIVE_BREAKOUT_FORCE_SELL_PATH))
        elif parsed.path == "/live-breakout-log":
            self._json({"text": _read_last_log_run_at(LIVE_BREAKOUT_LOG_PATH)})
        elif parsed.path == "/live-log":
            self._json({"text": _read_last_log_run(), "running": _live_running["running"]})
        elif parsed.path in STATIC:
            mime, filename = STATIC[parsed.path]
            self._file(mime, os.path.join(BASE_DIR, filename))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            length = 0
        raw    = self.rfile.read(length)

        if self._cross_site():
            self._json({"ok": False, "error": "cross-site request refused"}, status=403)
            return

        if self.path == "/notify-test":
            # Fires one specimen buy + sell through every enabled sink. The
            # macOS banner fails SILENTLY when Script Editor is not allowed in
            # System Settings -> Notifications, so "did it arrive" can only be
            # answered by the user looking at their Mac and phone.
            try:
                import notify
                lines = []
                res = notify.send_test(out=lines.append)
                res["log"] = "\n".join(lines)
                self._json(res)
            except Exception as e:                     # noqa: BLE001
                self._json({"ok": False, "error": str(e)})
            return
        if self.path == "/settings":
            try:
                self._save_settings(json.loads(raw.decode()))
            except Exception as e:
                self._json({"ok": False, "error": str(e)},
                           status=400 if isinstance(e, (ValueError, TypeError, KeyError)) else 500)
            return
        if self.path == "/watchlist":
            try:
                data   = json.loads(raw.decode())
                path   = str(data.get("path", ""))
                action = data.get("action", "add")
                with _watchlist_lock:
                    wl = _read_watchlist()
                    if action == "add" and path not in wl:
                        wl.append(path)
                    elif action == "remove" and path in wl:
                        wl.remove(path)
                    _write_watchlist(wl)
                    with _dashboard_cache_lock:
                        _dashboard_cache.pop('favorites', None)
                self._json({"ok": True, "watchlist": wl})
            except Exception as e:
                self._json({"ok": False, "error": str(e)},
                           status=400 if isinstance(e, (ValueError, TypeError, KeyError)) else 500)
            return
        if self.path == "/alerts":
            try:
                data   = json.loads(raw.decode())
                action = data.get("action", "add")
                path   = str(data.get("path", ""))
                with _alerts_lock:
                    alerts = _read_alerts()
                    if action == "remove":
                        alerts = [a for a in alerts if a.get("path") != path]
                    elif action == "add":
                        alerts = [a for a in alerts if a.get("path") != path]
                        alerts.append({
                            "path":      path,
                            "name":      str(data.get("name", "")),
                            "condition": str(data.get("condition", "above")),
                            "target":    float(data.get("target", 0)),
                        })
                    _write_alerts(alerts)
                self._json({"ok": True, "alerts": alerts})
            except Exception as e:
                self._json({"ok": False, "error": str(e)},
                           status=400 if isinstance(e, (ValueError, TypeError, KeyError)) else 500)
            return
        if self.path == "/paper-trades":
            try:
                data   = json.loads(raw.decode())
                action = data.get("action", "add")
                with _paper_trades_lock:
                    trades = _read_paper_trades()
                    if action == "remove":
                        trade_id = str(data.get("id", ""))
                        trades = [t for t in trades if t.get("id") != trade_id]
                    elif action == "add":
                        entry_price = float(data["entry_price"])
                        entry_ts    = int(data.get("entry_ts", time.time() * 1000))
                        trade_id    = f"{entry_ts}_{data.get('insref', '')}"
                        trades.append({
                            "id":            trade_id,
                            "rel_path":      str(data.get("rel_path", "")),
                            "name":          str(data.get("name", "")),
                            "insref":        str(data.get("insref", "")),
                            "entry_price":   entry_price,
                            "entry_ts":      entry_ts,
                            "target_price":  round(entry_price * 1.02, 4),
                            "stop_price":    round(entry_price * 0.99, 4),
                            "exit_ts_target": None,
                            "exit_ts_stop":   None,
                            "first_exit":     None,
                            "exit_price_t7":  None,
                            "exit_ts_t7":     None,
                            "status":         "open",
                        })
                    elif action == "evaluate":
                        _evaluate_paper_trades(trades)
                    _write_paper_trades(trades)
                self._json({"ok": True, "trades": trades})
            except Exception as e:
                self._json({"ok": False, "error": str(e)},
                           status=400 if isinstance(e, (ValueError, TypeError, KeyError)) else 500)
            return
        if self.path in ("/update-isins", "/update-lists"):
            status, job = ((_isin_status, _do_update_isins) if self.path == "/update-isins"
                           else (_list_status, _do_update_lists))
            # Claim the job here, under the lock. The flag used to be set inside
            # the worker, after it had parsed stock_names.csv, so two quick
            # clicks started two runs and doubled the Millistream requests.
            with _refresh_status_lock:
                if status["running"]:
                    self._json({"error": "already running"})
                    return
                status.update({"running": True, "done": 0, "total": 0, "updated": 0,
                               "failed": 0, "elapsed_s": 0, "message": "Starting…"})
            threading.Thread(target=job, daemon=True).start()
            self._json({"started": True})
            return
        if self.path == "/live-run":
            self._json(_start_live_run())
            return
        if self.path == "/live-approved":
            self._mutate_ticker_list(raw, _live_approved_lock,
                                     _read_live_approved, _write_live_approved, "approved")
            return
        if self.path == "/live-cross-approved":
            # Removed with x-4 (2026-09-03): Live Cross auto-enters, so an
            # approval queue has nothing to consume it. Answered explicitly
            # rather than deleted, so an old cached page gets an error it can
            # show instead of writing to a file no engine reads any more.
            self._json({"ok": False,
                        "error": "Live Cross auto-enters since x-4 — there is no approval queue."},
                       status=410)
            return
        if self.path == "/live-force-entry":
            self._mutate_ticker_list(raw, _live_force_entry_lock,
                                     _read_live_force_entry, _write_live_force_entry, "forced")
            return
        if self.path in ("/live-force-sell", "/live-patterns-force-sell", "/live-cross-force-sell",
                         "/live-breakout-force-sell"):
            # Queue (or unqueue) a user-requested "sell now" for one position.
            # The engine executes it on the next run via apply_exit_checks(force_sells=...).
            if self.path.endswith("/live-patterns-force-sell"):
                path_const, lock = LIVE_PATTERNS_FORCE_SELL_PATH, _live_patterns_force_sell_lock
                read_wallet = _read_live_patterns_portfolio
            elif self.path.endswith("/live-cross-force-sell"):
                path_const, lock = LIVE_CROSS_FORCE_SELL_PATH, _live_cross_force_sell_lock
                read_wallet = _read_live_cross_portfolio
            elif self.path.endswith("/live-breakout-force-sell"):
                path_const, lock = LIVE_BREAKOUT_FORCE_SELL_PATH, _live_breakout_force_sell_lock
                read_wallet = _read_live_breakout_portfolio
            else:
                path_const, lock = LIVE_FORCE_SELL_PATH, _live_force_sell_lock
                read_wallet = _read_live_portfolio

            def _refuse_if_not_open(ticker):
                # A queued ticker is only ever consumed when THAT ticker exits
                # with reason MANUAL, so one queued against a position that is
                # already closed is never consumed — and the page can be a whole
                # 3-minute tick stale, so clicking "Sell now" on a row the engine
                # just closed at TP was enough to strand one. It then sits in the
                # file until the engine re-enters that name and market-sells the
                # brand-new position on its first tick. Refuse it at the door.
                positions = (read_wallet() or {}).get("positions") or {}
                if ticker not in positions:
                    return (f"{ticker} is not an open position in this wallet — "
                            "the engine may have already closed it. Refresh the page.")
                return None

            self._mutate_ticker_list(raw, lock,
                                     lambda: _read_force_sell_file(path_const),
                                     lambda items: _write_force_sell_file(path_const, items),
                                     "queued", validate_add=_refuse_if_not_open)
            return
        if self.path == "/live-limit-orders":
            # Place (or cancel) a user buy limit order for a pending primary
            # signal. The engine fills it at limit_price on the next run once the
            # market trades at/below it; good-for-the-day only (see live_signals
            # section 4b). insref/info are enriched from the engine's latest
            # pending_signals snapshot so the queue is self-contained.
            try:
                data   = json.loads(raw.decode())
                action = data.get("action", "add")
                ticker = str(data.get("ticker", "")).strip()
                if not ticker:
                    self._json({"ok": False, "error": "missing ticker"}, status=400)
                    return
                with _live_limit_orders_lock:
                    orders = _read_live_limit_orders()
                    if action == "add":
                        try:
                            price = float(data.get("price"))
                        except (TypeError, ValueError):
                            self._json({"ok": False, "error": "invalid price"}, status=400)
                            return
                        if not (0 < price < float("inf")):     # also refuses NaN
                            self._json({"ok": False, "error": "price must be a positive number"},
                                       status=400)
                            return
                        # Enrich insref/info/source from whichever of the three
                        # signal lists the ticker is in: primary pending signals,
                        # watchlist hits (from_watchlist), or near-misses (forced).
                        pf = _read_live_portfolio()
                        pend = {p["ticker"]: p for p in (pf.get("pending_signals") or [])}
                        wl   = {w["ticker"]: w for w in (pf.get("last_watchlist_hits") or [])}
                        nm   = {n["ticker"]: n for n in (pf.get("last_near_misses") or [])}
                        if ticker in pend:
                            src = pend[ticker]
                            from_watchlist, forced = bool(src.get("from_watchlist")), bool(src.get("forced"))
                        elif ticker in wl:
                            src, from_watchlist, forced = wl[ticker], True, False
                        elif ticker in nm:
                            src, from_watchlist, forced = nm[ticker], False, True
                        else:
                            self._json({"ok": False,
                                        "error": f"{ticker} is not a current signal/watchlist/near-miss"},
                                       status=409)
                            return
                        import datetime as _dt
                        orders[ticker] = {
                            "insref":         src.get("insref"),
                            "limit_price":    round(price, 4),
                            "placed_date":    _dt.datetime.now(_dt.timezone.utc).date().isoformat(),
                            "placed_ts":      _dt.datetime.now().replace(microsecond=0).isoformat(),
                            "info":           src.get("info"),
                            "from_watchlist": from_watchlist,
                            "forced":         forced,
                        }
                    elif action == "remove":
                        orders.pop(ticker, None)
                    _write_live_limit_orders(orders)
                self._json({"ok": True, "orders": orders})
            except Exception as e:
                self._json({"ok": False, "error": str(e)},
                           status=400 if isinstance(e, (ValueError, TypeError, KeyError)) else 500)
            return

        body = urllib.parse.parse_qs(raw.decode())

        if self.path == "/stop":
            webController.stop_search()
            self.send_response(200)
            self.end_headers()
        elif self.path == "/start" and not webController.status["running"]:
            try:
                start_index = int(body.get("start", [0])[0])
                end_index   = int(body.get("end",   [1000])[0])
            except (TypeError, ValueError, IndexError):
                start_index, end_index = 0, 1000
            threading.Thread(target=webController.run_search,
                             args=(start_index, end_index, _refresh_worker_count()),
                             daemon=True).start()
            self.send_response(200)
            self.end_headers()
        elif self.path == "/refresh":
            self._refresh(body.get("path", [""])[0],
                          auto=body.get("auto", [""])[0] == "1",
                          wait=body.get("wait", [""])[0] == "1")
        elif self.path == "/refresh-indices":
            _do_refresh_indices()
            self._json({"ok": True, "count": len(MARKET_INDICES)})
        elif self.path == "/refresh-all":
            with _refresh_status_lock:
                if _refresh_all_status["running"]:
                    self._json({"error": "already running"})
                    return
                uf = _load_settings().get("update_filter")
                update_filter = uf if isinstance(uf, dict) else None
                _refresh_all_status["running"] = True
                _refresh_all_status["done"]    = 0
                _refresh_all_status["total"]   = 0
                threading.Thread(target=_do_refresh_all, args=(update_filter,), daemon=True).start()
            self._json({"started": True})
        elif self.path == "/refresh-all-full":
            with _refresh_status_lock:
                if _refresh_all_status["running"]:
                    self._json({"error": "already running"})
                    return
                _refresh_all_status["running"] = True
                _refresh_all_status["done"]    = 0
                _refresh_all_status["total"]   = 0
                threading.Thread(target=_do_refresh_all, args=(None,), daemon=True).start()
            self._json({"started": True})
        elif self.path == "/dead-instruments-recheck":
            # Make every confirmed entry due, so the next sweep fetches each one
            # once: a success takes it off the list, a 403 schedules its next
            # re-check. Merged under _dead_lock, and a sweep already running
            # re-reads the file before it writes, so this survives either way.
            import datetime as _dt
            now_s  = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
            queued = 0
            with _dead_lock:
                dead = _load_dead()
                for entry in dead.values():
                    if entry.get("dead_since"):
                        entry["recheck_at"] = now_s
                        queued += 1
                if queued:
                    _save_dead(dead)
            self._json({"ok": True, "queued": queued})
        elif self.path == "/backfill-history":
            with _refresh_status_lock:
                if _backfill_status["running"]:
                    self._json({"error": "already running"})
                    return
                _backfill_status["running"] = True
                threading.Thread(target=_do_backfill, daemon=True).start()
            self._json({"started": True})
        else:
            self.send_response(200)
            self.end_headers()

    def _dead_instruments(self):
        """Summary of the delisted skip list for the Settings page, rules
        included, so the page explains itself without hardcoding them."""
        import datetime as _dt
        now  = _dt.datetime.now(_dt.timezone.utc)
        dead = _load_dead()
        skipping = due = pending = 0
        next_recheck = None
        groups, equities = {}, []
        for key, entry in dead.items():
            if not entry.get("dead_since"):
                pending += 1
                continue
            if _dead_skipping(entry, now):
                skipping += 1
                at = _parse_utc(entry["recheck_at"])
                if next_recheck is None or at < next_recheck:
                    next_recheck = at
            else:
                due += 1
            group = (entry.get("type") or "?", entry.get("currency") or "?")
            groups[group] = groups.get(group, 0) + 1
            if entry.get("type") == "Equity":
                equities.append((key, entry))

        # Equities are the only type the engines trade, so they are named, with
        # the display name from stock_names.csv rather than the folder's.
        names = _load_names() if equities else {}

        def display_name(key, entry):
            row = names.get(int(key)) if key.isdigit() else None
            return (row[0] if row and row[0] else entry.get("name")) or "?"

        self._json({
            "skipping":     skipping,
            "due":          due,
            "pending":      pending,
            "next_recheck": next_recheck.isoformat() if next_recheck else None,
            "groups": [{"type": t, "currency": c, "count": n}
                       for (t, c), n in sorted(groups.items(), key=lambda kv: -kv[1])],
            "equities": sorted(
                ({"name": display_name(key, entry), "currency": entry.get("currency"),
                  "dead_since": entry.get("dead_since"), "recheck_at": entry.get("recheck_at")}
                 for key, entry in equities),
                key=lambda e: e["name"].lower()),
            "rules": {"confirm_hours":    _DEAD_CONFIRM_S // 3600,
                      "recheck_days":     _DEAD_RECHECK_DAYS,
                      "recheck_max_days": _DEAD_RECHECK_MAX_DAYS},
        })

    def _refresh(self, rel_path, auto=False, wait=False):
        parts = rel_path.strip("/").split("/")
        if len(parts) != 3:
            self._json({"error": "Invalid path"})
            return
        inst_type, currency, folder = parts
        stock_dir = os.path.normpath(os.path.join(INST_DIR, rel_path))
        if not stock_dir.startswith(INST_DIR):
            self._json({"error": "Access denied"})
            return
        try:
            sep    = folder.index("_")
            insref = int(folder[:sep])
            name   = folder[sep + 1:]
        except (ValueError, AttributeError):
            self._json({"error": "Cannot parse stock folder name"})
            return
        if auto:
            # The page's timer, not a person. When nothing new can have traded,
            # do not spend a Millistream request on it.
            import datetime as _dt
            why = _auto_refresh_skip_reason(_dt.datetime.now(), inst_type, currency)
            if why:
                self._json({"ok": True, "skipped": why})
                return
        args = (rel_path, inst_type, currency, stock_dir, insref, name)
        if wait:
            # The stock page reads the CSV as soon as we answer. Answering before
            # the fetch had finished meant it always read the file from before
            # the refresh: every refresh showed the previous cycle's data and
            # Refresh Now needed two clicks. So for that caller, do it here.
            self._json({"ok": True, "refreshed": _do_refresh_one(*args)})
            return
        # The dashboard and the search page fire this and navigate straight
        # away. They must not sit on a slow feed, so they keep the thread.
        threading.Thread(target=_do_refresh_one, args=args, daemon=True).start()
        self._json({"ok": True})

    def _save_settings(self, new_settings):
        validated = {}
        if "refresh_interval_s" in new_settings:
            validated["refresh_interval_s"] = max(0, int(new_settings["refresh_interval_s"]))
        if "trades_limit" in new_settings:
            validated["trades_limit"] = max(10, min(50, int(new_settings["trades_limit"])))
        if "update_filter" in new_settings:
            f = new_settings["update_filter"]
            if isinstance(f, dict):
                validated["update_filter"] = {
                    "types":      list(f["types"])      if isinstance(f.get("types"),      list) else None,
                    "currencies": list(f["currencies"]) if isinstance(f.get("currencies"), list) else None,
                }
            else:
                validated["update_filter"] = {"types": None, "currencies": None}
        if "auto_refresh_enabled" in new_settings:
            validated["auto_refresh_enabled"] = bool(new_settings["auto_refresh_enabled"])
        if "auto_refresh_weekend_minutes" in new_settings:
            validated["auto_refresh_weekend_minutes"] = max(1, int(new_settings["auto_refresh_weekend_minutes"]))
        if "auto_refresh_market_minutes" in new_settings:
            validated["auto_refresh_market_minutes"] = max(1, int(new_settings["auto_refresh_market_minutes"]))
        if "auto_refresh_off_hours_minutes" in new_settings:
            validated["auto_refresh_off_hours_minutes"] = max(1, int(new_settings["auto_refresh_off_hours_minutes"]))
        if "market_hours_start" in new_settings:
            validated["market_hours_start"] = max(0, min(23, int(new_settings["market_hours_start"])))
        if "market_hours_end" in new_settings:
            validated["market_hours_end"] = max(0, min(23, int(new_settings["market_hours_end"])))
        if "refresh_workers" in new_settings:
            validated["refresh_workers"] = max(1, min(MAX_REFRESH_WORKERS,
                                                     int(new_settings["refresh_workers"])))
        # Only the toggles this POST actually carries; they are merged onto the
        # stored block under _settings_lock below, so the read they merge into
        # cannot be overtaken by a second checkbox click.
        notif_changes = None
        if "notifications" in new_settings:
            n = new_settings["notifications"]
            if isinstance(n, dict):
                notif_changes = {}
                for key in ("enabled", "macos", "macos_sound", "ntfy"):
                    if key in n:
                        notif_changes[key] = bool(n[key])
                if "ntfy_server" in n:
                    # An allowed origin only — see _validated_ntfy_server(). A
                    # value we will not send credentials to is refused out loud
                    # rather than dropped, which used to answer {"ok": true}
                    # while quietly keeping the old server.
                    srv = _validated_ntfy_server(n.get("ntfy_server"))
                    if srv is None:
                        self._json({"ok": False,
                                    "error": ("ntfy_server must be one of: "
                                              + ", ".join(_allowed_ntfy_origins())
                                              + " — a self-hosted one goes in .env "
                                                "as NTFY_SERVER, next to NTFY_TOPIC")},
                                   status=400)
                        return
                    notif_changes["ntfy_server"] = srv
        # Read-modify-write under one lock — see _settings_lock. The whole merge
        # has to be inside it, not just the write: two threads that both read
        # first and then write would each drop the other's toggle.
        with _settings_lock:
            existing = _load_settings()
            if notif_changes is not None:
                # Merge, don't replace: the page posts only the toggle that
                # changed, and a partial post must not wipe the other sinks.
                cur = dict(_DEFAULT_SETTINGS["notifications"])
                cur.update(existing.get("notifications") or {})
                cur.update(notif_changes)
                validated["notifications"] = cur
            existing.update(validated)
            if _settings_error["error"]:
                # The file on disk did not parse, so `existing` is defaults plus
                # this POST and the old contents are about to be overwritten.
                # Keep them: this is the one place a corrupt file may be moved
                # aside, because a good one replaces it on the very next line.
                try:
                    os.replace(SETTINGS_PATH, SETTINGS_PATH + f".corrupt-{int(time.time())}")
                except OSError:
                    pass
            # Atomic. This file is now written on every notification checkbox click
            # and read cross-process (lib/notify.py reads it on every engine flush),
            # so a truncating rewrite that lost the race served notification
            # DEFAULTS — every sink back on — to whoever read it mid-write, and a
            # crash mid-flush left it unparseable for good.
            ec.write_json_atomic(SETTINGS_PATH, existing, ensure_ascii=False)
        self._json({"ok": True})

    def _file(self, mime, path):
        try:
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.end_headers()
            self.wfile.write(data)
        except FileNotFoundError:
            self.send_response(404)
            self.end_headers()

    def _json(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def _mutate_ticker_list(self, raw, lock, read_fn, write_fn, result_key,
                            validate_add=None):
        """Add/remove one ticker in a shared list-of-tickers queue file under
        `lock`, then reply {ok, <result_key>: sorted list}. Backs the approval /
        forced-entry / force-sell POST endpoints, which differ only by which
        file+lock they touch and the key they echo back.

        `validate_add` (optional) vets a ticker before it is queued and returns
        a refusal string to reject it. Removals are never vetted: an entry that
        should not be in the file must always be removable."""
        try:
            data   = json.loads(raw.decode())
            action = data.get("action", "add")
            ticker = str(data.get("ticker", "")).strip()
            if not ticker:
                self._json({"ok": False, "error": "missing ticker"}, status=400)
                return
            if action == "add" and validate_add is not None:
                refusal = validate_add(ticker)
                if refusal:
                    self._json({"ok": False, "error": refusal}, status=409)
                    return
            with lock:
                items = read_fn()
                if action == "add" and ticker not in items:
                    items.append(ticker)
                elif action == "remove" and ticker in items:
                    items.remove(ticker)
                write_fn(items)
            self._json({"ok": True, result_key: sorted(set(items))})
        except Exception as e:
            # A failed write must not answer 200: the pages branch on res.ok
            # only, so a 200 {"error": ...} is indistinguishable from a queued
            # sell — the one manual override the owner has over TP/SL.
            self._json({"ok": False, "error": str(e)},
                       status=400 if isinstance(e, (ValueError, TypeError, KeyError)) else 500)

    def _stock_page(self, rel_path):
        if not rel_path:
            self.send_response(302)
            self.send_header("Location", "/stocksearch")
            self.end_headers()
            return
        target = os.path.normpath(os.path.join(INST_DIR, rel_path, "index.html"))
        if not target.startswith(INST_DIR):
            self.send_response(403)
            self.end_headers()
            return
        if not os.path.isfile(target):
            self.send_response(404)
            self.end_headers()
            return

        # Extract the STOCK JSON baked into the existing index.html and
        # re-render from the current stock_template.html so that template
        # changes (new panels, scripts, etc.) are always live.
        try:
            with open(target, encoding='utf-8') as f:
                old_html = f.read()
            m = re.search(r'const STOCK = ({.*?});', old_html)
            stock = json.loads(m.group(1)) if m else {}
        except Exception:
            stock = {}

        try:
            tpl_path = os.path.join(WEB_DIR, 'stock_template.html')
            with open(tpl_path, encoding='utf-8') as f:
                tpl = f.read()

            import html as _html
            shown_name  = stock.get('name', '')
            insref      = stock.get('insref', '')
            inst_type   = stock.get('type', '')
            currency    = stock.get('currency', '')

            # Inject the sibling chart sources that actually exist on disk:
            #   csvMain — accumulating intraday archive ({name}_{insref}.csv)
            #   csvHist — daily bars ({name}_{insref}_History.csv)
            # stock_page.js picks between these and csv7d per requested range.
            csv7d = stock.get('csv7d', '')
            if csv7d:
                for key, suffix in (('csvMain', '.csv'), ('csvHist', '_History.csv')):
                    rel = csv7d.replace('_7d.csv', suffix)
                    abs_path = os.path.normpath(os.path.join(INST_DIR, rel))
                    if abs_path.startswith(INST_DIR) and os.path.isfile(abs_path):
                        stock[key] = rel
                    else:
                        stock.pop(key, None)

            stock_json  = json.dumps(stock)
            type_badge  = f'<span class="badge badge-type">{_html.escape(inst_type)}</span>' if inst_type else ''
            curr_badge  = f'<span class="badge badge-curr">{_html.escape(currency)}</span>' if currency else ''

            rendered = (tpl
                .replace('{{NAME}}',       _html.escape(shown_name))
                .replace('{{INSREF}}',     str(insref))
                .replace('{{TYPE_BADGE}}', type_badge)
                .replace('{{CURR_BADGE}}', curr_badge)
                .replace('{{STOCK_JSON}}', stock_json))

            body = rendered.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            # Fallback to the static file if template rendering fails
            self._file("text/html; charset=utf-8", target)

    def _resolve_csv(self, rel_path):
        """Validate a client-supplied CSV path. Returns (abs_path, error_dict)."""
        if not rel_path.endswith(".csv"):
            return None, {"error": "Invalid file type"}
        target = os.path.normpath(os.path.join(INST_DIR, rel_path))
        if not target.startswith(INST_DIR):
            return None, {"error": "Access denied"}
        if not os.path.isfile(target):
            return None, {"error": "File not found"}
        return target, None

    def _csv(self, rel_path):
        target, err = self._resolve_csv(rel_path)
        if err:
            self._json(err)
            return
        rows = []
        with open(target, newline="", encoding="utf-8") as f:
            for row in csv.reader(f):
                if len(row) >= 2:
                    try:
                        rows.append([float(row[0]), float(row[1]), float(row[2]) if len(row) > 2 else 0.0])
                    except ValueError:
                        pass
        self._json(rows)

    def _csv_span(self, rel_path):
        """Cheap coverage probe for a chart CSV.

        The stock page uses this to pick the most detailed source that actually
        covers a requested range: the accumulating intraday archive
        ({name}_{insref}.csv) when it reaches back far enough, otherwise the
        daily _History.csv. Results are cached per (path, mtime, size) so
        repeated range switches cost nothing.
        """
        target, err = self._resolve_csv(rel_path)
        if err:
            self._json(err)
            return

        try:
            st = os.stat(target)
        except OSError as e:
            self._json({"error": str(e)})
            return
        key = (target, st.st_mtime_ns, st.st_size)

        with _csv_span_cache_lock:
            hit = _csv_span_cache.get(key)
        if hit is not None:
            self._json(hit)
            return

        # Hand-parsed rather than csv.reader: these files are plain
        # "ts,price,volume" with no quoting, and this runs over ~40k-row
        # archives on a low-power NAS. Days are bucketed in UTC, which is exact
        # here because Nordic session hours never straddle a UTC midnight.
        first = last = None
        rows = 0
        dates = set()
        with open(target, encoding="utf-8") as f:
            for line in f:
                comma = line.find(",")
                if comma <= 0:
                    continue
                try:
                    ts = float(line[:comma])
                except ValueError:
                    continue
                rows += 1
                if first is None or ts < first:
                    first = ts
                if last is None or ts > last:
                    last = ts
                dates.add(int(ts // 86400000))

        span = {
            "ok":        rows > 0,
            "rows":      rows,
            "first":     first,
            "last":      last,
            "dates":     len(dates),
            "span_days": ((last - first) / 86400000.0) if rows > 1 else 0.0,
        }

        with _csv_span_cache_lock:
            if len(_csv_span_cache) > 4000:
                _csv_span_cache.clear()
            _csv_span_cache[key] = span
        self._json(span)

    def _dashboard_data(self, mode=''):
        cache_key = mode or ''
        with _dashboard_cache_lock:
            if cache_key in _dashboard_cache:
                self._json(_dashboard_cache[cache_key])
                return

        results = []
        if not os.path.isdir(INST_DIR):
            self._json(results)
            return

        names           = _load_names()
        watchlist_paths = set(_read_watchlist())

        _LIST_MODES = {
            'spotlight':   'spotlight',
            'first_north': 'first north',
            'small_cap':   'small cap',
            'mid_cap':     'mid cap',
            'large_cap':   'large cap',
        }

        for inst_type in sorted(os.listdir(INST_DIR)):
            type_dir = os.path.join(INST_DIR, inst_type)
            if not os.path.isdir(type_dir):
                continue
            for currency in sorted(os.listdir(type_dir)):
                currency_dir = os.path.join(type_dir, currency)
                if not os.path.isdir(currency_dir):
                    continue
                for stock_folder in sorted(os.listdir(currency_dir)):
                    stock_dir = os.path.join(currency_dir, stock_folder)
                    if not os.path.isdir(stock_dir):
                        continue

                    sep_idx    = stock_folder.find('_')
                    cname      = stock_folder[sep_idx + 1:] if sep_idx >= 0 else stock_folder
                    stock_path = f'{inst_type}/{currency}/{stock_folder}'
                    try:
                        insref_int = int(stock_folder[:sep_idx]) if sep_idx >= 0 else -1
                    except ValueError:
                        insref_int = -1

                    if mode == 'omxs30':
                        if not (inst_type == 'Equity' and currency == 'SEK' and cname in OMXS30_NAMES):
                            continue
                    elif mode == 'favorites':
                        if stock_path not in watchlist_paths:
                            continue
                    elif mode in _LIST_MODES:
                        mlist = names.get(insref_int, ("", "", ""))[2].lower() if insref_int >= 0 else ""
                        if _LIST_MODES[mode] not in mlist:
                            continue
                    elif mode == 'screener':
                        if inst_type != 'Equity':
                            continue

                    seven_d = next(
                        (f for f in sorted(os.listdir(stock_dir)) if f.endswith('_7d.csv')),
                        None
                    )
                    if not seven_d:
                        continue
                    rows_ts = []
                    try:
                        with open(os.path.join(stock_dir, seven_d), newline='', encoding='utf-8') as f:
                            for row in csv.reader(f):
                                if len(row) >= 2:
                                    try:
                                        rows_ts.append((float(row[0]), float(row[1])))
                                    except ValueError:
                                        pass
                    except OSError:
                        continue
                    if not rows_ts:
                        continue
                    rec_ts   = rows_ts[-1][0]
                    cutoff   = rec_ts - 24 * 3600 * 1000
                    day_rows = [(ts, p) for ts, p in rows_ts if ts >= cutoff]
                    if not day_rows:
                        day_rows = rows_ts[-1:]
                    prices   = [p for _, p in rows_ts]
                    first_p  = day_rows[0][1]
                    last_p   = rows_ts[-1][1]
                    change   = last_p - first_p
                    pct      = (change / first_p * 100) if first_p else 0

                    if mode == 'screener':
                        import datetime as _dt
                        _UTC = _dt.timezone.utc
                        day_map = {}
                        for ts, p in rows_ts:
                            d = _dt.datetime.fromtimestamp(ts / 1000, tz=_UTC).date()
                            if d not in day_map:
                                day_map[d] = []
                            day_map[d].append(p)
                        sorted_days = sorted(day_map.keys())
                        if len(sorted_days) < 2:
                            continue
                        prev_close = day_map[sorted_days[-2]][-1]
                        dod_pct    = (last_p - prev_close) / prev_close * 100 if prev_close else 0
                        last_5     = sorted_days[-5:]
                        high_5d    = max(p for d in last_5 for p in day_map[d])
                        if dod_pct <= 1.0 or last_p >= high_5d * 0.995:
                            continue
                        change = last_p - prev_close
                        pct    = dod_pct

                    step  = max(1, len(prices) // 30)
                    spark = prices[::step]
                    if spark[-1] != prices[-1]:
                        spark.append(prices[-1])

                    display_name = names.get(insref_int, (cname,))[0] if insref_int >= 0 else cname
                    results.append({
                        'name':     display_name,
                        'insref':   stock_folder[:sep_idx] if sep_idx >= 0 else '',
                        'type':     inst_type,
                        'currency': currency,
                        'path':     stock_path,
                        'price':    last_p,
                        'change':   change,
                        'pct':      pct,
                        'spark':    spark,
                        'last_ts':  rec_ts,
                    })
        with _dashboard_cache_lock:
            _dashboard_cache[cache_key] = results
        self._json(results)

    def _search(self, query):
        results = []
        q = query.strip().lower()
        if not os.path.isdir(INST_DIR):
            self._json(results)
            return
        names = _load_names()
        for inst_type in sorted(os.listdir(INST_DIR)):
            type_dir = os.path.join(INST_DIR, inst_type)
            if not os.path.isdir(type_dir):
                continue
            for currency in sorted(os.listdir(type_dir)):
                currency_dir = os.path.join(type_dir, currency)
                if not os.path.isdir(currency_dir):
                    continue
                for stock_folder in sorted(os.listdir(currency_dir)):
                    stock_dir = os.path.join(currency_dir, stock_folder)
                    if not os.path.isdir(stock_dir):
                        continue
                    csvs = sorted(f for f in os.listdir(stock_dir) if f.endswith(".csv"))
                    if not csvs:
                        continue
                    sep    = stock_folder.find('_')
                    try:
                        insref_int   = int(stock_folder[:sep]) if sep >= 0 else -1
                        display_name = names.get(insref_int, (stock_folder[sep + 1:] if sep >= 0 else stock_folder,))[0]
                    except ValueError:
                        display_name = stock_folder[sep + 1:] if sep >= 0 else stock_folder
                    if q and (
                        q not in stock_folder.lower() and
                        q not in display_name.lower() and
                        q not in inst_type.lower() and
                        q not in currency.lower()
                    ):
                        continue
                    results.append({
                        "folder":   stock_folder,
                        "name":     display_name,
                        "type":     inst_type,
                        "currency": currency,
                        "csvs":     csvs,
                        "path":     f"{inst_type}/{currency}/{stock_folder}",
                    })
        self._json(results)

    def _insref_arg(self, parsed):
        """`insref` from the query string: "" when absent, the digits when
        valid, and None, after answering 400, for anything else.

        The value goes into a Millistream URL right next to the token.
        parse_qs has already decoded %26 and %3D, so a caller could append
        parameters to the upstream request, and a space or control character
        makes http.client raise InvalidURL, whose message quotes the whole
        request path. The fetchers returned that message, token and all."""
        raw = urllib.parse.parse_qs(parsed.query).get("insref", [""])[0].strip()
        if raw and not (raw.isascii() and raw.isdigit() and len(raw) <= 12):
            self._json({"error": "bad insref"}, status=400)
            return None
        return raw

    def _cross_site(self):
        """True when a browser sent this request from a page on another origin.

        Every POST here changes state (queue a sell, save settings, start a
        sweep) and none needs a custom header, so a page on any site the owner
        has open could send one as a "simple" request, with no preflight and
        without being on the LAN. Browsers label such a request: Sec-Fetch-Site
        says cross-site, and Origin (Referer where Origin is absent) names the
        page that sent it. Our own pages always send an Origin equal to the
        Host they were loaded from.

        A request carrying none of these headers is curl or a script. That is
        allowed: the server is LAN-only by design and has no login. Not covered:
        DNS rebinding, where the attacker's own name resolves to this machine
        and Origin therefore equals Host; that needs a Host allow-list."""
        h = self.headers
        if (h.get("Sec-Fetch-Site") or "").strip().lower() == "cross-site":
            return True
        host = (h.get("Host") or "").strip().lower()
        for name in ("Origin", "Referer"):
            val = (h.get(name) or "").strip()
            if not val:
                continue
            if val.lower() == "null":       # sandboxed frame, file:// or data: page
                return True
            try:
                return urllib.parse.urlsplit(val).netloc.lower() != host
            except ValueError:
                return True
        return False

    def _ls(self, rel_path):
        target = os.path.normpath(os.path.join(INST_DIR, rel_path)) if rel_path else INST_DIR
        if not target.startswith(INST_DIR):
            self._json({"error": "Access denied"})
            return
        if not os.path.isdir(target):
            self._json({"entries": [], "path": "", "parent": None})
            return
        entries = [
            {"name": name, "is_dir": os.path.isdir(os.path.join(target, name))}
            for name in sorted(os.listdir(target))
        ]
        rel = os.path.relpath(target, INST_DIR)
        current = "" if rel == "." else rel
        parent = None
        if current:
            parent_rel = os.path.relpath(os.path.dirname(target), INST_DIR)
            parent = "" if parent_rel == "." else parent_rel
        self._json({"path": current, "entries": entries, "parent": parent})


# How often the scheduler looks at the clock. It used to pick an interval and
# sleep for all of it in one go (15 minutes in market hours, hours otherwise).
# Two things went wrong with that:
#   · The sleep does not advance while the Mac is asleep. A laptop that slept
#     overnight woke with most of a 4-hour sleep still to run, so the price
#     files stayed at yesterday afternoon's state until late morning. Since
#     pat-6 live_patterns refuses such files, which is correct, but then waits.
#   · The interval was fixed when the sleep began. A sweep that ended at 08:55
#     (off-hours) slept until 12:55, straight through the market open.
# The loop now wakes every _AUTO_REFRESH_POLL_S and asks one question: has the
# interval that applies RIGHT NOW passed since the last sweep ended? Looking at
# the clock costs nothing; a sweep is still only started when one is due, so
# the request rate is the configured one. The difference is at most one sweep
# per wake-up and one at the market open (owner-approved 2026-11-15).
_AUTO_REFRESH_POLL_S = 30
# Two polls this far apart mean the process was suspended in between (the Mac
# slept). The first poll after that only notes it: the network needs a moment,
# and a catch-up sweep fired into a dead connection would fail on every
# instrument and then not be retried for a full interval.
_AUTO_REFRESH_WAKE_GAP_S = 120
# The running scheduler's own clock (baseline, last_poll), module level so the
# 'Price sweep' health row can tell a live scheduler from a dead one.
_AUTO_REFRESH_SCHED = {"baseline": None, "last_poll": None}


def _auto_refresh_interval(settings, now):
    """(seconds, label): how long after one sweep ends the next is due, at
    local time `now`. Tolerates a hand-edited settings.json: a value that is
    not a number falls back to the default instead of raising inside the
    scheduler thread, where an exception used to end scheduled sweeps until the
    next restart with nothing on screen."""
    def num(key, default, low):
        try:
            v = int(settings.get(key, default))
        except (TypeError, ValueError):
            return default
        # Below the allowed minimum (the Settings page never saves that, a
        # hand edit can): use the default, never a tighter schedule.
        return v if v >= low else default
    if now.weekday() >= 5:          # Saturday=5, Sunday=6
        minutes, kind = num("auto_refresh_weekend_minutes", 240, 1), "weekend"
    elif num("market_hours_start", 9, 0) <= now.hour < num("market_hours_end", 17, 0):
        minutes, kind = num("auto_refresh_market_minutes", 15, 1), "market hours"
    else:
        minutes, kind = num("auto_refresh_off_hours_minutes", 60, 1), "off-hours"
    return minutes * 60, f"{minutes}-min ({kind})"


def _auto_refresh_tick(sched, now_wall, now_local):
    """One look at the clock. Starts a sweep (and blocks until it ends) when
    one is due; otherwise returns at once. The return value says what happened,
    for the tests: 'woke', 'disabled', 'not-due', 'busy' or 'sweep'.

    `sched` carries 'baseline' (when this process started: the interval is
    measured from there until a sweep has finished, because the start-up sweep
    covers that moment) and 'last_poll'."""
    woke = now_wall - sched["last_poll"] > _AUTO_REFRESH_WAKE_GAP_S
    sched["last_poll"] = now_wall
    if woke:
        print("[auto-refresh] Back after a pause (Mac asleep?) — checking the schedule on the next poll.")
        return "woke"
    settings = _load_settings()
    if not settings.get("auto_refresh_enabled", True):
        return "disabled"
    interval, label = _auto_refresh_interval(settings, now_local)
    last_end = _refresh_all_status.get("finished_at") or sched["baseline"]
    if now_wall - last_end < interval:
        return "not-due"
    with _refresh_status_lock:
        if _refresh_all_status["running"]:
            return "busy"       # its end resets the clock; nothing to add
        uf = settings.get("update_filter")
        update_filter = uf if isinstance(uf, dict) else None
        _refresh_all_status["running"] = True
        _refresh_all_status["done"]    = 0
        _refresh_all_status["total"]   = 0
    late_min = int((now_wall - last_end - interval) // 60)
    print(f"[auto-refresh] Starting {label} scheduled update"
          + (f" ({late_min} min overdue)…" if late_min >= 2 else "…"))
    _do_refresh_all(update_filter)
    print("[auto-refresh] Scheduled update complete.")
    return "sweep"


def _auto_refresh_loop():
    import datetime as _dt
    sched = _AUTO_REFRESH_SCHED
    sched.update(baseline=time.time(), last_poll=time.time())
    while True:
        time.sleep(_AUTO_REFRESH_POLL_S)
        try:
            if _auto_refresh_tick(sched, time.time(), _dt.datetime.now()) == "sweep":
                # The sweep ran inside the tick. Restart the poll clock, or a
                # slow sweep (a VPN makes one take minutes) would read as the
                # Mac having slept.
                sched["last_poll"] = time.time()
        except Exception as e:
            # Never let the scheduler thread die: it is a daemon thread, so its
            # death is silent and scheduled sweeps simply stop.
            print(f"[auto-refresh] scheduler error, will try again: {e!r}")


def _startup_refresh():
    settings = _load_settings()
    if not settings.get("auto_refresh_enabled", True):
        print("[startup] Auto-refresh disabled — skipping startup update.")
        return
    with _refresh_status_lock:
        if _refresh_all_status["running"]:
            print("[startup] A refresh is already running — skipping startup update.")
            return
        _refresh_all_status["running"] = True
        _refresh_all_status["done"]    = 0
        _refresh_all_status["total"]   = 0
    # Honour the same update_filter the scheduled loop uses. Sweeping every
    # instrument on disk instead of the configured slice is a ~60x bigger job
    # and used to make every launch a multi-hour crawl.
    uf = settings.get("update_filter")
    update_filter = uf if isinstance(uf, dict) else None
    print(f"[startup] Starting update of {_filter_label(update_filter)}…")
    _do_refresh_all(update_filter)
    print("[startup] Startup update complete.")


class QuietHTTPServer(ThreadingHTTPServer):
    """Suppress benign connection-reset tracebacks from clients that drop
    mid-request (mobile / Tailscale roaming, tab closes, browser prefetch
    cancels). Real errors still log normally.

    Threaded, not serial. Several GET routes block on a Millistream fetch
    inside the handler (/quote and /orderbook 8s, /trades 15s, /calendar 6s on
    a cache miss), and on the single-threaded base class that stalled *every*
    other request for the whole timeout — including the POST behind "Sell now",
    which could miss a 3-minute engine tick while a background stock page was
    waiting on the tape. The shared state files are guarded by per-file locks
    plus engine_common's atomic writer, so concurrent handlers are safe.
    """
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


PORT = 8765

if __name__ == "__main__":
    threading.Thread(target=_auto_refresh_loop, daemon=True).start()
    threading.Thread(target=_startup_refresh, daemon=True).start()
    threading.Thread(target=_health_watchdog_loop, daemon=True).start()
    server = QuietHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Opening browser at http://localhost:{PORT}")
    webbrowser.open(f"http://localhost:{PORT}")
    server.serve_forever()
