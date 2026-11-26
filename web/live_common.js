// Shared display helpers for the live-engine pages (live_signals, live_patterns,
// live_cross, live_overview). Loaded as a plain <script> *before* each page's
// inline script, so these become page-level globals — previously every page
// carried its own byte-identical copy of this block.

const fmt   = (n, d = 0) => Number(n).toLocaleString('sv-SE', { maximumFractionDigits: d, minimumFractionDigits: d });
// Compact-format an ISO timestamp "2026-05-19T10:23:45" -> "2026-05-19 10:23:45"
const fmtTs = ts => ts ? String(ts).replace('T', ' ').slice(0, 19) : '';
const pct   = (n, d = 2) => `${n >= 0 ? '+' : ''}${(n * 100).toFixed(d)}%`;
const sign  = n => n >= 0 ? `+${fmt(n, 0)}` : fmt(n, 0);
const cls   = n => n > 0 ? 'up' : (n < 0 ? 'down' : 'neutral');
const esc   = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const SELL_MIN_RET = 0.0075;   // UI gate: sell button unlocks at ≥+0.75% unrealized

// Render a ticker as a link to its stock page when we know its CSV path, else
// plain (escaped) text. Reads the page-global `tickerPaths` map if present.
function tickerLink(name) {
  const paths = (typeof tickerPaths !== 'undefined') ? tickerPaths : null;
  const path = paths ? paths[name] : null;
  if (!path) return esc(name);
  return `<a href="/view?path=${encodeURIComponent(path)}" class="ticker-link">${esc(name)}</a>`;
}

// ── engine health banner ─────────────────────────────────────────────────────
// Two multi-week outages ran completely unnoticed: the engines were dark from
// 2026-06-16 to 2026-07-28, and the EOD sweep + daily OHLC capture were blocked
// by a 6-second clock bug from 2026-06-13 to 2026-08-18. In both cases the pages
// kept rendering a healthy-looking wallet. Every live page now polls /live-health
// and puts anything degraded at the top, where it cannot be missed.

function renderHealthBanner(h) {
  let el = document.getElementById('health-banner');
  const bad = [...h.engines, ...h.jobs].filter(i => i.status !== 'ok');
  if (!bad.length) { if (el) el.remove(); return; }

  if (!el) {
    el = document.createElement('div');
    el.id = 'health-banner';
    const nav = document.querySelector('nav');
    if (nav && nav.parentNode) nav.parentNode.insertBefore(el, nav.nextSibling);
    else document.body.insertBefore(el, document.body.firstChild);
  }
  el.className = `health-banner ${h.worst}`;
  const noun = bad.length === 1 ? 'component is' : 'components are';
  el.innerHTML =
    `<div class="hb-title">⚠ ${bad.length} ${noun} not healthy</div>` +
    `<ul>${bad.map(i => `<li><span class="hb-name">${esc(i.name)}</span> — ${esc(i.detail)}</li>`).join('')}</ul>`;
}

// ── what the engine could not do, and how fresh this page is ────────────────
// The engines persist force_sell_blocked (a Sell now waiting for a price),
// exit_pass (whether the last run checked exits) and, for Patterns,
// detector_errors, each with a reason. Nothing showed them: a deferred Sell
// now read 'Sell queued' indefinitely (the standing rule: gates must surface).
const _ROUTINE_EXIT_SKIPS = [/^no open positions$/, /^pre-open tick/, /^feed still on/, /^no feed probe yet/];

function renderEngineNotices(p) {
  const warn = [], info = [];
  for (const b of (Array.isArray(p && p.force_sell_blocked) ? p.force_sell_blocked : [])) {
    if (b && b.ticker) warn.push(`Sell now for ${esc(b.ticker)} is waiting: ${esc(b.reason || 'no live price')}`
      + (b.ts ? ` (checked ${esc(fmtTs(b.ts))})` : '') + '. It stays queued.');
  }
  const de = p && p.detector_errors;
  const byPat = de && de.by_pattern && typeof de.by_pattern === 'object' ? de.by_pattern : {};
  const errs = Object.entries(byPat).map(([name, d]) =>
    `${esc(name)} failed on ${Number(d && d.count) || 0} name(s), e.g. ${esc(d && d.sample_ticker)}: ${esc(d && d.sample)}`);
  if (errs.length) warn.push(`Pattern detectors raised errors on the last scan: ${errs.join('; ')}.`);
  const ep = p && p.exit_pass;
  if (ep && ep.ran === false && ep.reason) {
    const routine = _ROUTINE_EXIT_SKIPS.some(re => re.test(String(ep.reason)));
    if (!routine) warn.push(`Exits were not checked on the last run: ${esc(ep.reason)}.`);
    else if (ep.reason !== 'no open positions') info.push(`Exits wait: ${esc(ep.reason)}.`);
  }
  let el = document.getElementById('engine-notices');
  if (!warn.length && !info.length) { if (el) el.remove(); return; }
  if (!el) {
    const row = document.querySelector('.stat-row');
    if (!row || !row.parentNode) return;
    el = document.createElement('div');
    el.id = 'engine-notices';
    row.parentNode.insertBefore(el, row);
  }
  if (warn.length) {
    el.className = 'health-banner warn';
    el.innerHTML = `<div class="hb-title">⚠ The engine could not do everything on its last run</div>`
      + `<ul>${warn.concat(info).map(i => `<li>${i}</li>`).join('')}</ul>`;
  } else {
    el.className = 'section-subtitle';
    el.innerHTML = info.join(' ');
  }
}

// One line saying when the page last got data and how old the engine's own
// run is. A failed refresh used to leave the previous figures up with only a
// console message, so a page whose server had stopped looked live.
let _lastGoodRefresh = null;
function markRefresh(ok, lastRun) {
  const now = new Date();
  if (ok) _lastGoodRefresh = now;
  let el = document.getElementById('refresh-status');
  if (!el) {
    const row = document.querySelector('.stat-row');
    if (!row || !row.parentNode) return;
    el = document.createElement('div');
    el.id = 'refresh-status';
    row.parentNode.insertBefore(el, row);
  }
  const hms = d => d.toTimeString().slice(0, 8);
  if (ok) {
    const t = lastRun ? new Date(lastRun) : null;
    let age = '';
    if (t && !isNaN(t.getTime())) {
      const min = Math.max(0, Math.round((now - t) / 60000));
      age = ` · engine last ran ${min < 1 ? 'under a minute' : min + ' min'} ago`;
    }
    el.className = 'section-subtitle';
    el.textContent = `Page updated ${hms(now)}${age}.`;
  } else {
    el.className = 'health-banner warn';
    el.textContent = `Could not reach the server at ${hms(now)}`
      + (_lastGoodRefresh ? `; the figures below are from ${hms(_lastGoodRefresh)}.` : '.');
  }
}

function refreshHealth() {
  fetch('/live-health')
    .then(r => r.json())
    .then(renderHealthBanner)
    .catch(() => {});
}

document.addEventListener('DOMContentLoaded', () => {
  refreshHealth();
  setInterval(refreshHealth, 60_000);
});

// ── trade scoring ────────────────────────────────────────────────────────────
// The three engines no longer share a TP/SL pair, so neither can they share a
// break-even win rate. Patterns runs TP +2.0% / SL -2.0% (a 1:1 bet, paying
// only above 50%); Signals has run TP +3.0% / SL -1.0% since sig-10 and Cross
// the same pair since x-4, both from 2026-09-03 (a 3:1 bet, paying above 25%).
// The pages used to hard-code three *different*
// thresholds: 80% on Signals (left over from the 0.5%/-2.0% strategy retired
// 2026-05-23) and 33% on Patterns (left over from the +2/-1 stop, widened
// 2026-05-25). Patterns' 50.9% WR rendered as a comfortable pass against its
// stale 33% label when it was in fact sitting exactly on the break-even line.
// Signals moved to SL -1.0% on 2026-08-24 (and TP +3.0% on 2026-09-03) while
// Patterns stayed at +2/-2, so this can no longer be one shared
// number. Each page declares its own
// engine's CURRENT pair via setBreakeven(); the 0.50 default is the -2.0% case,
// so a page that forgets to call it still gets the stricter bar rather than a
// flattering one. `let`, not `const`, precisely so a page can override it.
let BREAKEVEN_WR = 0.50;

// ── broker fees ──────────────────────────────────────────────────────────────
// The wallet endpoints serve every figure after broker fees
// (lib/engine_common.py costs_view): trades opened since 2026-11-16 are booked
// that way by the engines, older ones get an estimated fee when the wallet is
// read. COST_ROUND_TRIP is the buy fee plus the sell fee as a fraction of the
// position. It stays 0 until a wallet has told the page the rate (applyCosts),
// so a server that predates the cost model changes nothing here.
let COST_ROUND_TRIP = 0;
let _bePair = null;

// (|SL| + fees) / (TP + |SL|) — the win rate at which expectancy is zero: a win
// pays TP minus the fees and a loss costs |SL| plus them.
const _beWr = (tp, sl) => (Math.abs(sl) + COST_ROUND_TRIP) / (tp + Math.abs(sl));
const setBreakeven = (tp, sl) => { _bePair = [tp, sl]; return (BREAKEVEN_WR = _beWr(tp, sl)); };

// One sentence (or two) on what the figures include. '' when the wallet
// carries no costs block, i.e. the server has not been restarted yet.
function costsNoteText(c) {
  const rate = c ? Number(c.rate) : NaN;
  if (!(rate > 0)) return '';
  const ratePct = (rate * 100).toFixed(3).replace(/0+$/, '').replace(/\.$/, '');
  let s = `All figures are after broker fees: ${ratePct}% of each order, on the buy and on the sell.`;
  const est = Number(c.estimated_sek) || 0;
  if (est > 0) {
    const n = (Number(c.estimated_trades) || 0) + (Number(c.estimated_open) || 0);
    s += ` Trades opened before 2026-11-16 were booked without a fee. For those ${n} the fee is `
       + `estimated, ${fmt(est, 0)} SEK in all, and taken off the cash shown here`
       + (typeof c.cash_booked === 'number' ? ` (booked cash: ${fmt(c.cash_booked, 0)} SEK).` : '.');
  }
  return s;
}

// Call with the wallet a page just fetched, BEFORE rendering it: sets the fee
// behind the break-even bar and puts the note under the stat tiles.
function applyCosts(p) {
  const c = p && p.costs;
  const rate = c ? Number(c.rate) : NaN;
  COST_ROUND_TRIP = (rate > 0 && rate < 0.05) ? 2 * rate : 0;
  if (_bePair) BREAKEVEN_WR = _beWr(_bePair[0], _bePair[1]);
  const text = costsNoteText(c);
  let el = document.getElementById('costs-note');
  if (!text) { if (el) el.remove(); return; }
  if (!el) {
    const row = document.querySelector('.stat-row');
    if (!row || !row.parentNode) return;
    el = document.createElement('div');
    el.id = 'costs-note';
    el.className = 'section-subtitle';
    row.parentNode.insertBefore(el, row.nextSibling);
  }
  el.textContent = text;
}

// `breakeven` defaults to the page's CURRENT pair, which is the right bar for a
// tile about the strategy running today and the wrong one for anything that
// spans generations. Cross showed why: all 27 of its closed trades are x-1,
// taken at +2/-2 where 50% is break-even, and 43% of them won — a loss, and the
// realised P&L beside it read -9,469 SEK. Scored against x-4's 25% bar the same
// 43% rendered green, i.e. "the confluence gate is working, size it up". So the
// bar is now an argument: pass the one the trades were actually taken under
// (verBreakeven) whenever rows are grouped by version. A `null` breakeven means
// no pair is on record for those trades — the caller gets '' and the number
// renders uncoloured, which is honest, rather than being graded against a
// threshold that never applied to it.
const wrClass = (wr, breakeven = BREAKEVEN_WR) =>
  wr === null || wr === undefined || breakeven === null || breakeven === undefined ? ''
    : (wr > breakeven ? 'up' : (wr < breakeven ? 'down' : 'neutral'));

// Positions the engine was not running to manage, booked STALE past their exit
// date (see STALE_EXIT_GRACE_DAYS in live_signals.py). The cash moved for real
// so they stay in realised P&L, but their exit price reflects whenever the
// engine came back rather than any strategy rule — so they must not score.
// Also left out: a position sold at its last real price after days without a
// quote (unmanaged, see NO_QUOTE_FLAG_SESSIONS in live_signals.py).
const scoredTrades = list => (list || []).filter(t => t.reason !== 'STALE' && !t.unmanaged);

// Held names the engine has had no real quote for, for several sessions
// (wallet.unquoted_positions). Sell now is unlocked for them whatever the
// unrealised figure, because the figure is not a market price.
function unquotedMap(p) {
  const m = new Map();
  for (const u of (Array.isArray(p && p.unquoted_positions) ? p.unquoted_positions : [])) {
    if (u && u.ticker) m.set(u.ticker, u);
  }
  return m;
}
function noQuoteSellTitle(u) {
  const n = Number(u.sessions) || 0;
  return `No quote for ${n} session${n === 1 ? '' : 's'} (last real price ${u.last_price} on ${u.since}). `
       + 'Sell now books it at that price, marked unmanaged and left out of the win rate.';
}

// ── cap tier ─────────────────────────────────────────────────────────────────
// stock_names.csv carries the Stockholm cap tier (large / mid / small cap) in
// its last column. live_cross had a Tier column first, fed by a value its
// engine stamped onto each candidate ("large cap" / "mid/small"); serving the
// map straight from the CSV gives every live page the same pill — at full
// precision, and without each engine having to plumb a tier through its state.
let tierMap = {};
let _tierPromise = null;

// Fetch once per page load; safe to await from every refresh().
function loadTiers() {
  if (!_tierPromise) {
    _tierPromise = fetch('/live-tiers')
      .then(r => r.json())
      .then(m => { tierMap = (m && typeof m === 'object') ? m : {}; })
      .catch(() => { _tierPromise = null; });
  }
  return _tierPromise;
}

// `fallback` covers names the CSV has no tier for (delisted, renamed, or a
// venue outside the Nordic cap lists) — live_cross passes its engine value.
function tierPill(name, fallback) {
  return `<span class="pill tier-pill">${esc(tierMap[name] || fallback || '?')}</span>`;
}

const tierCell = (name, fallback) => `<td>${tierPill(name, fallback)}</td>`;

// ── sector ───────────────────────────────────────────────────────────────────
// Column 5 of stock_names.csv, backfilled by scripts/tag_sectors.py from the
// feed's numeric `sector`/`sectorname` pair. Added 2026-08-31: on that session
// four of the day's six exits were property names that stopped out together,
// and nothing in the project stored a sector, so a book with 4 correlated
// positions rendered identically to one with 4 unrelated ones.
//
// Informational only. No engine gates on it.
let sectorMap = {};
let _sectorPromise = null;

function loadSectors() {
  if (!_sectorPromise) {
    _sectorPromise = fetch('/live-sectors')
      .then(r => r.json())
      .then(m => { sectorMap = (m && typeof m === 'object') ? m : {}; })
      .catch(() => { _sectorPromise = null; });
  }
  return _sectorPromise;
}

const sectorOf = name => sectorMap[name] || '';

function sectorPill(name) {
  const s = sectorOf(name);
  // The full name also goes in `title`: the open-positions table ellipsises
  // this cell (.positions-table .sector-cell), and Swedish sector names are
  // long phrases — "Personal Care, Drug and Grocery Stores" used to wrap to
  // four lines and steal the width the Action column needs.
  return s ? `<span class="pill sector-pill" title="${esc(s)}">${esc(s)}</span>` : '';
}

// "Exit by" cell for the three open-positions tables. Target exit date, with
// the entry DAY beneath it and the full entry timestamp on the tooltip.
//
// The cell is nowrap (.exit-cell) and used to render two 19-character
// timestamps stacked. In a 14-column table inside a 1116px content box that
// cost ~55px, and the column that paid for it was Action — the one cell that
// must never be clipped, because it holds the Sell button. Shared rather than
// inlined per page so the three engine pages cannot drift apart.
const exitCell = pos => {
  const full = fmtTs(pos.entry_ts) || pos.entry_date || '';
  return `<td class="exit-cell mobile-hide">${esc(pos.target_exit_date || '')}`
       + `<div class="small" title="${esc(full)}">from ${esc(full.slice(0, 10))}</div></td>`;
};

// [{sector, tickers, n, cost, pct}] heaviest first — mirrors
// engine_common.sector_concentration so the page and the log agree.
function sectorConcentration(positions) {
  const groups = {};
  let total = 0;
  (positions || []).forEach(p => {
    const sec  = sectorOf(p.ticker) || '(unknown)';
    const cost = Number(p.cost) || 0;
    (groups[sec] = groups[sec] || { sector: sec, tickers: [], n: 0, cost: 0 });
    groups[sec].tickers.push(p.ticker);
    groups[sec].n += 1;
    groups[sec].cost += cost;
    total += cost;
  });
  return Object.values(groups)
    .map(g => ({ ...g, pct: total ? (g.cost / total) * 100 : 0 }))
    .sort((a, b) => b.cost - a.cost || b.n - a.n);
}

// ── version stamps ───────────────────────────────────────────────────────────
// Every position the engines open is stamped with the app version (which build
// of the code) and the strategy version (which generation of tradeable
// parameters) — see lib/version.py. Only the strategy tier is worth grouping
// performance by: an app version bumps on CSS tweaks too, which would scatter
// ~100 trades across dozens of buckets with n<=2 each.
//
// The pill answers the question the 2026-08-18 review had to answer by hand:
// which code was live when this trade was opened. The -1% -> -2% stop widening
// on 2026-05-25 moved break-even WR from 33% to 50% and took an audit to find.

let verLedger = null;
let _verPromise = null;

function loadVersions() {
  if (!_verPromise) {
    _verPromise = fetch('/changelog-data')
      .then(r => r.json())
      .then(d => { verLedger = d && !d.error ? d : null; })
      .catch(() => { _verPromise = null; });
  }
  return _verPromise;
}

// The strategy_history row for engine+version, for tooltips.
function verInfo(engine, ver) {
  const hist = verLedger && verLedger.strategy_history ? verLedger.strategy_history[engine] : null;
  if (!hist) return null;
  return hist.find(r => r.version === ver) || null;
}

// The TP/SL pair a version actually traded, expressed as its break-even win
// rate, parsed out of that version's strategy_history `params` free text
// ("TP +2.0% / SL -2.0% / 7d hold"). CHANGELOG.json carries no numeric tp/sl
// fields yet; reading the string it already publishes keeps the ledger the one
// source of truth instead of a second copy of every historical pair living here
// and drifting out of step with it.
//
// A version that changed something other than the pair may not restate it —
// x-2 reads "entries paused, exits still managed" — so the pair carries forward
// from the most recent earlier version that does state one, which is what such
// a row means (under x-2 exits went on being managed at x-1's +2/-2). The walk
// is ordered by `from` because strategy_history is not stored chronologically:
// new rows are prepended, so patterns reads pat-5, pat-1, pat-2, ... in file
// order.
//
// Returns null when nothing on record states a pair, so the caller can decline
// to colour the number rather than grade it against a guess.
function verBreakeven(engine, ver) {
  const hist = verLedger && verLedger.strategy_history ? verLedger.strategy_history[engine] : null;
  if (!hist) return null;
  const chron = [...hist].sort((a, b) =>
    String(a.from || '9999').localeCompare(String(b.from || '9999')));
  const at = chron.findIndex(r => r.version === ver);
  if (at < 0) return null;
  for (let i = at; i >= 0; i--) {
    const m = /TP\s*\+?(\d+(?:\.\d+)?)\s*%\s*\/\s*SL\s*-?(\d+(?:\.\d+)?)\s*%/i
      .exec(chron[i].params || '');
    if (m) {
      const tp = parseFloat(m[1]);
      const sl = Math.abs(parseFloat(m[2]));
      // tp and sl are in percent here, COST_ROUND_TRIP is a fraction.
      if (tp + sl > 0) return (sl + COST_ROUND_TRIP * 100) / (tp + sl);
    }
  }
  return null;
}

// Render one trade's / position's strategy version as a pill linking to the
// changelog. `rec` is a closed_trade or position dict.
function verPill(engine, rec) {
  const ver = rec && rec.strategy_version;
  if (!ver) return `<span class="pill ver-pill none" title="Opened before version tracking existed, and its entry date predates this engine's recorded history.">—</span>`;
  const info    = verInfo(engine, ver);
  const current = verLedger && verLedger.strategy_versions
                && verLedger.strategy_versions[engine] === ver;
  const back    = rec.version_source === 'backfilled';
  const bits = [];
  if (info && info.params) bits.push(info.params);
  if (info && info.from)   bits.push(`live from ${info.from}`);
  if (rec.app_version)     bits.push(`app v${rec.app_version}`);
  if (info && info.note)   bits.push(info.note);
  bits.push(back
    ? 'Version INFERRED from entry date — see scripts/backfill_versions.py'
    : 'Version stamped by the engine at entry');
  const klass = `pill ver-pill${back ? ' backfilled' : ''}${current ? ' current' : ''}`;
  return `<a href="/changelog#${encodeURIComponent(ver)}" class="${klass}" `
       + `title="${esc(bits.join('\n'))}">${esc(ver)}${back ? '*' : ''}</a>`;
}

const verCell = (engine, rec, tdClass = '') =>
  `<td class="${tdClass}">${verPill(engine, rec)}</td>`;

// "By version" analytics panel — the payoff of stamping. Groups closed trades
// by strategy version so a parameter change can be judged against the one
// before it instead of re-audited by hand.
//
// Scoring matches the rest of the page: realised P&L counts every exit, WR and
// average return count scoredTrades() only (STALE exits are outage artefacts).
// Each row is graded against ITS OWN version's break-even, not the page's
// current one — a table whose whole purpose is to separate generations must not
// score a +2/-2 generation against the +3/-1 bar of the generation that
// replaced it, which is exactly how Cross's losing 43% x-1 row came out green.
function renderVersionBreakdown(engine, closed, bodyId) {
  const body = document.getElementById(bodyId);
  if (!body) return;
  const groups = new Map();
  (closed || []).forEach(t => {
    const k = t.strategy_version || 'unversioned';
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(t);
  });

  // Chronological by the version's own start date, so the table reads as a
  // timeline; unknown versions sort last.
  const order = v => {
    const i = verInfo(engine, v);
    return i && i.from ? i.from : '9999';
  };
  const rows = [...groups.keys()].sort((a, b) => order(a).localeCompare(order(b)))
    .map(v => {
      const all    = groups.get(v);
      const scored = scoredTrades(all);
      const n      = scored.length;
      const wins   = scored.filter(t => (t.pnl_sek || 0) > 0).length;
      const wr     = n ? wins / n : null;
      const avgRet = n ? scored.reduce((s, t) => s + (t.ret_pct || 0), 0) / n : null;
      const total  = all.reduce((s, t) => s + (t.pnl_sek || 0), 0);
      const info   = verInfo(engine, v);
      const excl   = all.length - n;
      const be     = verBreakeven(engine, v);
      const beNote = wr === null ? ''
        : (be === null
            ? `No TP/SL on record for ${v} — win rate left uncoloured rather than `
              + `graded against another generation's bar`
            : `${(be*100).toFixed(0)}% break-even under ${v}'s own TP/SL pair`
              + (info && info.params ? ` (${info.params})` : ''));
      return `
        <tr>
          <td>${verPill(engine, all[0])}</td>
          <td class="num" title="${excl ? esc(excl + ' STALE exit(s) excluded from WR / avg ret') : ''}">${n}${excl ? `<span class="ver-excl">+${excl}</span>` : ''}</td>
          <td class="num ${wrClass(wr, be)}" title="${esc(beNote)}">${wr === null ? '—' : (wr*100).toFixed(0) + '%'}</td>
          <td class="num ${avgRet === null ? '' : cls(avgRet)}">${avgRet === null ? '—' : pct(avgRet, 2)}</td>
          <td class="num ${cls(total)}">${sign(total)}</td>
          <td class="mobile-hide ver-note">${info ? esc(info.note) : ''}</td>
        </tr>`;
    }).join('');
  body.innerHTML = rows || '<tr><td colspan="6" class="empty-row">No closed trades yet</td></tr>';
}

// ── table pagination ─────────────────────────────────────────────────────────
// Shared by all three live pages. Lifted out of live_signals.html once Patterns
// and Cross needed it: both were rendering `sorted.slice(0, 30)`, which quietly
// hid every trade past the 30th — Patterns had 75 closed trades and showed 30
// with nothing on the page to say so.
//
// setData() caches the full array plus a row-renderer (which captures its
// calling closure, e.g. lastLimitOrders), so Prev/Next can re-slice between
// the pages' auto-refreshes without re-fetching. The footer stays hidden while
// everything fits on one page.
const PAGE_SIZE = 10;

// `emptyMsg` may be a function, for a table whose empty state depends on why it
// is empty — the overview's trade feed distinguishes "nothing traded yet" from
// "nothing matches the current filter chips", which read identically otherwise.
function makePager(ids, colspan, emptyMsg, pageSize = PAGE_SIZE) {
  const state = { page: 1, data: [], rowFn: null };
  function render() {
    const body  = document.getElementById(ids.body);
    const pager = document.getElementById(ids.pager);
    if (!body) return;
    if (!state.data.length) {
      const msg = (typeof emptyMsg === 'function') ? emptyMsg() : emptyMsg;
      body.innerHTML = `<tr><td colspan="${colspan}" class="empty-row">${msg}</td></tr>`;
      if (pager) pager.style.display = 'none';
      return;
    }
    const totalPages = Math.max(1, Math.ceil(state.data.length / pageSize));
    if (state.page > totalPages) state.page = totalPages;
    if (state.page < 1) state.page = 1;
    const start = (state.page - 1) * pageSize;
    const pageRows = state.data.slice(start, start + pageSize);
    body.innerHTML = pageRows.map(state.rowFn).join('');
    if (!pager) return;
    if (state.data.length <= pageSize) {
      pager.style.display = 'none';
    } else {
      pager.style.display = '';
      document.getElementById(ids.info).textContent =
        `Showing ${start + 1}–${start + pageRows.length} of ${state.data.length}  ·  Page ${state.page} of ${totalPages}`;
      document.getElementById(ids.prev).disabled = state.page <= 1;
      document.getElementById(ids.next).disabled = state.page >= totalPages;
    }
  }
  return {
    setData(data, rowFn) { state.data = data; state.rowFn = rowFn; render(); },
    change(delta) { state.page += delta; render(); },
    // Jump back to the first page. setData() deliberately *keeps* the current
    // page so a 2-minute auto-refresh doesn't yank the reader back to the top;
    // a filter change is the opposite case and calls this first.
    reset() { state.page = 1; },
  };
}

// ── quote quality: spread + staleness ────────────────────────────────────────
// Both were folded out of the standalone "Live quotes" table on Signals and now
// ride on the Open positions row of every live page.
//
// The spread is graded against the position's OWN take-profit distance rather
// than a fixed percentage, so it stays honest if an engine runs a different TP:
// a 1% spread against a +2% target is half the edge, and the engines' liquidity
// gate screens median VOLUME, not spread, so nothing declines a name for a wide
// quote. Display only.
const SPREAD_WARN = 0.25;   // spread >= 25% of the TP distance
const SPREAD_BAD  = 0.50;   // >= 50% — half the edge goes to the spread

function spreadInfo(lq, pos, now) {
  lq = lq || {};
  const spr    = (lq.bid != null && lq.ask != null) ? (lq.ask - lq.bid) : null;
  const pct_    = (spr != null && now) ? spr / now : null;
  const tpDist = (pos && pos.tp && pos.entry_price) ? (pos.tp / pos.entry_price - 1) : null;
  const share  = (pct_ != null && tpDist) ? pct_ / tpDist : null;
  const cls_   = share == null ? '' : share >= SPREAD_BAD ? 'neg' : share >= SPREAD_WARN ? 'warn' : '';
  const title  = spr == null
    ? 'No bid/ask in the last quote'
    : `Bid ${fmt(lq.bid, 2)} / Ask ${fmt(lq.ask, 2)}`
      + (lq.diff_pct != null ? ` · day ${lq.diff_pct >= 0 ? '+' : ''}${lq.diff_pct.toFixed(2)}%` : '')
      + (share != null ? ` — ${(share*100).toFixed(0)}% of this position's +${(tpDist*100).toFixed(2)}% target` : '');
  return { pct: pct_, share, cls: cls_, title };
}

// A spread is never negative, so it renders unsigned (pct() would prefix a '+').
const spreadCell = (lq, pos, now, tdClass = 'num mobile-hide') => {
  const s = spreadInfo(lq, pos, now);
  return `<td class="${tdClass} ${s.cls}" title="${esc(s.title)}">`
       + `${s.pct != null ? (s.pct*100).toFixed(2) + '%' : '—'}</td>`;
};

// 'stale' means the live fetch failed on the last run and the engine kept the
// previous good quote rather than showing a synthetic price — see
// build_quote_snapshot() in lib/engine_common.py. Without this the row shows a
// plausible-looking price with no hint that P&L is behind.
const staleMark = lq => (lq && lq.source === 'stale')
  ? ' <span class="q-stale" title="Live quote unavailable on the last run — this is the previous good price, so P&amp;L may be behind">stale</span>'
  : '';
