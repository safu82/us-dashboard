#!/usr/bin/env python3
"""Yahoo Finance Live Price Updater — Railway worker.

Always-on worker (Procfile `worker`). During the US regular session, pre- and
post-market, and the overnight session (21:00-04:00 ET, from 2026-12-06) it
polls the Yahoo v8 chart endpoint for every held ticker plus the
index/benchmark symbols and upserts them into `live_prices`. Overnight trades
aren't on the chart endpoint, so in that session prices come from Yahoo's
websocket stream instead (yahoo_stream.py). This replaces the old Google
Sheets + proxy-server price path.

Port of the India `zerodha_rest_updater_railway.py`, minus the Zerodha auth
layer (Yahoo needs no token) and the paper-trading fill/stop logic (Phase 4).

Scheduling is ET-aware via `America/New_York`, so US daylight-saving shifts
are handled automatically.

Env vars (a .env file in the repo root is auto-loaded for local runs;
on Railway set them as service variables):
  SUPABASE_URL
  SUPABASE_SERVICE_KEY
"""

import os
import time
import traceback
from datetime import date, datetime, timedelta, timezone

import requests
import pytz
from supabase import create_client
from dotenv import load_dotenv

# Paper-trader constants + helpers, imported so the inline fill / stop / MFE
# checks below stay 1:1 with the EOD scanner. Any tier-sizing change in
# paper_trader.py flows here automatically.
from paper_trader import (
    SLIPPAGE_BPS, STOP_ATR_MULT,
    size_position, trading_days_between, to_float, to_int,
)
from yahoo_stream import PriceStream

load_dotenv()

SUPABASE_URL = os.environ.get('SUPABASE_URL')
SUPABASE_SERVICE_KEY = os.environ.get('SUPABASE_SERVICE_KEY')
if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
    raise SystemExit('SUPABASE_URL and SUPABASE_SERVICE_KEY must be set')

supabase = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
et = pytz.timezone('America/New_York')

POLL_REGULAR  = 15      # seconds between price cycles during regular session
POLL_EXTENDED = 60      # slower polling during pre/post-market (thin liquidity)
POLL_OVERNIGHT_IDLE = 300  # overnight cycle that found no overnight prints: back off
TICKER_REFRESH = 300    # re-check holdings/transactions/paper-trades every 5 min
PENDING_MAX_TRADING_DAYS = 2   # pending paper trades that can't fill within 2td expire
AH_PM_ALERT_THRESHOLD = 2.0    # % move in PM/AH on a held ticker => alert
AH_PM_ALERT_DEDUPE_HOURS = 12  # don't re-log the same ticker within this window

# Index / benchmark symbols streamed alongside holdings (Yahoo symbols).
# SPY is included so we have an S&P 500 read during pre/post-market — the
# raw ^GSPC index doesn't trade extended hours (computed from constituents).
INDEX_TICKERS = ['^GSPC', '^IXIC', '^DJI', '^VIX', 'SPY']

YAHOO_HOSTS = ['https://query1.finance.yahoo.com',
               'https://query2.finance.yahoo.com']
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')


def is_market_open():
    """US regular session: 09:30-16:00 ET, Mon-Fri.
    Used to gate paper-trader fills + intraday stops (regular session only)."""
    now = datetime.now(et)
    if now.weekday() >= 5:
        return False
    start = now.replace(hour=9, minute=30, second=0, microsecond=0)
    end = now.replace(hour=16, minute=0, second=0, microsecond=0)
    return start <= now <= end


def current_session_phase():
    """Returns 'REGULAR' / 'PRE' / 'POST' / 'OVERNIGHT' / 'CLOSED'.
    Extended hours = 4-9:30 ET and 16-20 ET. From 2026-12-06 US stocks also
    trade overnight, 21:00-04:00 ET, opening Sunday to Thursday evenings
    (Nasdaq, NYSE Arca, Cboe EDGX, 24X). 20-21 ET, Friday night and Saturday
    stay CLOSED."""
    now = datetime.now(et)
    wd = now.weekday()          # Mon=0 ... Sun=6
    minutes = now.hour * 60 + now.minute
    if minutes >= 21 * 60 and wd in (6, 0, 1, 2, 3):
        return 'OVERNIGHT'
    if minutes < 4 * 60 and wd in (0, 1, 2, 3, 4):
        return 'OVERNIGHT'
    if wd >= 5:
        return 'CLOSED'
    if 9 * 60 + 30 <= minutes < 16 * 60:
        return 'REGULAR'
    if 4 * 60 <= minutes < 9 * 60 + 30:
        return 'PRE'
    if 16 * 60 <= minutes < 20 * 60:
        return 'POST'
    return 'CLOSED'


def overnight_session_start(now):
    """21:00 ET on the evening the overnight session `now` falls in began."""
    day = now.date() if now.hour >= 21 else now.date() - timedelta(days=1)
    return et.localize(datetime(day.year, day.month, day.day, 21, 0))


def get_streaming_tickers():
    """Holdings + transaction-ledger tickers + paper-trade tickers + index symbols.

    paper_trades pending rows need a live tick so paper_fill_pending.py can fill
    them at the D1 open. Open paper rows need a live tick so the Algo tab can
    show live unrealised P&L (and so the future intraday stop watcher works).
    Closed paper rows are excluded — no further pricing needed."""
    tickers = set(INDEX_TICKERS)
    try:
        for h in (supabase.table('holdings').select('ticker').execute().data or []):
            if h.get('ticker'):
                tickers.add(h['ticker'])
        for t in (supabase.table('transactions').select('ticker').execute().data or []):
            if t.get('ticker'):
                tickers.add(t['ticker'])
        for p in (supabase.table('paper_trades').select('ticker')
                          .in_('status', ['pending', 'open']).execute().data or []):
            if p.get('ticker'):
                tickers.add(p['ticker'])
    except Exception as e:
        print(f'WARN: could not load tickers from Supabase: {e}')
    return tickers


def fetch_quote(session, symbol):
    """Fetch one quote from the Yahoo v8 chart endpoint, with extended-hours.
    Returns dict(price, prev_close, volume, pre, post, today_regular_close,
    state) or None on failure.

    Uses interval=1m + range=2d + includePrePost=true. Yahoo's v8 meta does NOT
    expose preMarketPrice / postMarketPrice (only regularMarketPrice), AND
    meta.chartPreviousClose with interval=1m returns the wrong baseline (the
    close right before the chart data starts ~ 2 days back). So we walk the
    1-minute bars over 2 days, classify each by ET day + session window, and
    pick out:
      - prev_regular_close: yesterday's last regular-session bar close
                            (the standard "previous close" used for day-change %)
      - today_regular_close: today's last regular-session bar close
                             (baseline for after-hours % change)
      - latest_pre:  today's latest pre-market bar close
      - latest_post: today's latest post-market bar close
    """
    for host in YAHOO_HOSTS:
        try:
            url = f'{host}/v8/finance/chart/{symbol}?interval=1m&range=2d&includePrePost=true'
            r = session.get(url, timeout=10)
            if r.status_code != 200:
                continue
            j = r.json()
            result = j['chart']['result'][0]
            meta = result['meta']
            timestamps = result.get('timestamp') or []
            closes = (result.get('indicators', {}).get('quote', [{}])[0].get('close') or [])
            volume = meta.get('regularMarketVolume') or 0
            if not timestamps or not closes:
                continue

            today_et = datetime.now(et).date()
            today_pre = None
            today_post = None
            today_regular_last = None
            prior_regular_last = None  # last regular bar from any earlier day in the window

            for ts, c in zip(reversed(timestamps), reversed(closes)):
                if c is None:
                    continue
                dt_et = datetime.fromtimestamp(ts, tz=et)
                if dt_et.weekday() >= 5:
                    continue
                mins = dt_et.hour * 60 + dt_et.minute
                is_today    = (dt_et.date() == today_et)
                is_regular  = (9 * 60 + 30 <= mins < 16 * 60)
                is_pre      = (4 * 60      <= mins < 9 * 60 + 30)
                is_post     = (16 * 60     <= mins < 20 * 60)
                if is_today:
                    if is_regular and today_regular_last is None:
                        today_regular_last = float(c)
                    elif is_pre and today_pre is None:
                        today_pre = float(c)
                    elif is_post and today_post is None:
                        today_post = float(c)
                else:
                    if is_regular and prior_regular_last is None:
                        prior_regular_last = float(c)
                if today_pre is not None and today_post is not None \
                        and today_regular_last is not None and prior_regular_last is not None:
                    break

            # Fall back to meta.regularMarketPrice for the prev close baseline
            # if our 2d window didn't capture a prior regular bar (Monday after
            # a long weekend, holiday boundary, etc.). During PRE/POST,
            # regularMarketPrice IS the last regular session close.
            meta_reg = meta.get('regularMarketPrice')
            if prior_regular_last is None:
                if meta_reg is not None and today_regular_last is None:
                    # No regular bar today and no prior bar — assume meta is
                    # the most recent regular close
                    prior_regular_last = float(meta_reg)
                elif meta_reg is not None and today_regular_last is not None:
                    # We have today's regular bar but no prior — this is unusual
                    # (would need 2 days of regular bars in range); use meta as
                    # best guess of prev close
                    prior_regular_last = float(meta_reg)

            phase_now = current_session_phase()

            # Overnight print: the newest bar stamped since tonight's 21:00 ET
            # open. Only bars Yahoo actually carries count, so if Yahoo doesn't
            # serve the overnight session this stays None and nothing changes.
            overnight_last = None
            if phase_now == 'OVERNIGHT':
                start_ts = overnight_session_start(datetime.now(et)).timestamp()
                for ts, c in zip(reversed(timestamps), reversed(closes)):
                    if ts < start_ts:
                        break
                    if c is not None:
                        overnight_last = float(c)
                        break

            # Live LTP based on phase
            if phase_now == 'PRE' and today_pre is not None:
                ltp = today_pre
            elif phase_now == 'POST' and today_post is not None:
                ltp = today_post
            elif phase_now == 'REGULAR' and today_regular_last is not None:
                ltp = today_regular_last
            else:
                ltp = today_regular_last or prior_regular_last or float(meta_reg or 0)

            if not ltp or prior_regular_last is None:
                continue

            return {
                'price': float(ltp),
                'prev_close': float(prior_regular_last),  # yesterday's regular close = day-change baseline
                'volume': int(volume),
                'pre':   today_pre,
                'post':  today_post,
                'today_regular_close': today_regular_last,  # baseline for post-market % change
                'state': meta.get('marketState') or phase_now,
                'regular': today_regular_last or prior_regular_last,
                # Yahoo's official last close. Outside the regular session this
                # is the closing-auction price, which the last 1m bar (above)
                # can miss by a few cents; overnight change is measured from it.
                'official_close': float(meta_reg) if meta_reg else None,
                'overnight': overnight_last,
            }
        except Exception:
            continue
    return None


def fetch_and_update_prices(session, tickers, phase, stream=None):
    """Fetch every ticker, upsert the batch into live_prices.
    `phase` is the local session phase (REGULAR/PRE/POST/CLOSED) used to label
    the row; pre/post prices come from Yahoo's meta when available."""
    if phase == 'OVERNIGHT':
        return fetch_and_update_overnight(session, tickers, stream)
    updates = []
    now_iso = datetime.now(timezone.utc).isoformat()
    carry = overnight_rows_to_carry() if phase == 'PRE' else {}
    # Yahoo's chart endpoint can lag the extended session by hours (on
    # 24 Dec 2026 it had no bars at all for the day at 08:30 ET), so a stream
    # tick stamped inside the current PRE/POST window fills in the price.
    ticks = {}
    if stream is not None and phase in ('PRE', 'POST'):
        now_et = datetime.now(et)
        start_h = 4 if phase == 'PRE' else 16
        ticks = stream.latest(now_et.replace(hour=start_h, minute=0, second=0,
                                             microsecond=0).timestamp())
    for symbol in tickers:
        q = fetch_quote(session, symbol)
        if not q:
            continue
        tick = ticks.get(symbol)
        if tick:   # the stream's tick is the newest print there is
            q['pre' if phase == 'PRE' else 'post'] = tick['price']
            q['price'] = tick['price']
        # 04:00 ET handover: until a ticker's first pre-market bar, keep the
        # overnight print it closed the night on rather than dropping back to
        # yesterday's close. Same trade date, so nothing about the day changes.
        if phase == 'PRE' and q.get('pre') is None and symbol in carry:
            o = carry[symbol]
            updates.append({
                'ticker': symbol,
                'price': o['price'],
                'day_change': o['day_change'],
                'day_change_pct': o['day_change_pct'],
                'prev_close': o['prev_close'],
                'regular_close': o['regular_close'],
                'volume': q['volume'],
                'pre_market_price': None, 'pre_market_change_pct': None,
                'post_market_price': None, 'post_market_change_pct': None,
                'market_state': 'OVERNIGHT',
                'updated_at': now_iso,
            })
            continue
        day_change = q['price'] - q['prev_close']
        day_change_pct = (day_change / q['prev_close'] * 100) if q['prev_close'] else 0
        # Pre-market change is vs yesterday's regular close (= prev_close)
        # Post-market change is vs today's regular close (= today_regular_close)
        # — both match standard brokerage convention.
        pre  = q.get('pre')
        post = q.get('post')
        post_base = q.get('today_regular_close') or q['prev_close']
        pre_chg_pct  = ((pre  - q['prev_close']) / q['prev_close'] * 100) if (pre  and q['prev_close']) else None
        post_chg_pct = ((post - post_base)        / post_base        * 100) if (post and post_base)        else None
        # market_state: prefer Yahoo's classification, fall back to our local phase
        state = q.get('state') or phase

        updates.append({
            'ticker': symbol,
            'price': round(q['price'], 4),
            'day_change': round(day_change, 4),
            'day_change_pct': round(day_change_pct, 4),
            'prev_close': round(q['prev_close'], 4),
            'volume': q['volume'],
            'pre_market_price':       round(pre,  4) if pre  is not None else None,
            'pre_market_change_pct':  round(pre_chg_pct,  4) if pre_chg_pct  is not None else None,
            'post_market_price':      round(post, 4) if post is not None else None,
            'post_market_change_pct': round(post_chg_pct, 4) if post_chg_pct is not None else None,
            'market_state': state,
            # Frozen regular-session (4 PM ET) close, distinct from `price`
            # (which carries the live pre/post-market LTP). The EOD snapshot
            # values the book off this so it isn't skewed by after-hours drift.
            'regular_close': round(q['regular'], 4) if q.get('regular') is not None else None,
            'updated_at': now_iso,
        })
    if updates:
        supabase.table('live_prices').upsert(updates, on_conflict='ticker').execute()
    return len(updates)


def overnight_rows_to_carry():
    """Rows the overnight session that ended at 04:00 ET actually traded:
    {ticker: row}. Flat rows (no overnight print) are left out, since
    reverting those to the close changes nothing."""
    since = overnight_session_start(datetime.now(et)).astimezone(timezone.utc).isoformat()
    try:
        rows = (supabase.table('live_prices')
                .select('ticker, price, day_change, day_change_pct, prev_close, regular_close')
                .eq('market_state', 'OVERNIGHT').gte('updated_at', since)
                .execute().data or [])
    except Exception as e:
        print(f'WARN: could not read overnight rows: {e}')
        return {}
    return {r['ticker']: r for r in rows
            if r.get('price') is not None and r.get('day_change') not in (None, 0)}


def fetch_and_update_overnight(session, tickers, stream=None):
    """OVERNIGHT phase (21:00-04:00 ET). An overnight trade belongs to the
    NEXT trade date (exchange rule), so a row here starts a new day the way
    pre-market does: prev_close = the last regular close, day change = the
    overnight print against it.

    Writes nothing unless Yahoo returned at least one overnight print. If
    Yahoo doesn't carry the session, every row keeps its after-hours state
    exactly as it did before 23/5 trading. When it does, tickers that haven't
    traded yet are written flat at the close so the whole book reads as one
    trade date; index symbols (^GSPC etc.) don't trade and are left alone.
    pre/post columns aren't touched; the next PRE cycle rewrites them.

    Overnight prints come from Yahoo's websocket stream (`stream`, see
    yahoo_stream.py) because the chart endpoint doesn't carry them; a chart
    bar stamped after 21:00 ET is still used if Yahoo ever starts serving one.
    The chart call is still made per ticker for the base: the official last
    close, falling back to the last regular 1m bar.

    Returns the number of tickers with an overnight print."""
    rows, traded = [], 0
    now_iso = datetime.now(timezone.utc).isoformat()
    since = overnight_session_start(datetime.now(et)).timestamp()
    ticks = stream.latest(since) if stream is not None else {}
    for symbol in tickers:
        q = fetch_quote(session, symbol)
        if not q or not (q.get('official_close') or q.get('regular')):
            continue
        base = float(q.get('official_close') or q['regular'])
        tick = ticks.get(symbol)
        on = tick['price'] if tick else q.get('overnight')
        if on is None:
            if symbol.startswith('^'):
                continue
            px = base
        else:
            traded += 1
            px = on
        chg = px - base
        rows.append({
            'ticker': symbol,
            'price': round(px, 4),
            'day_change': round(chg, 4),
            'day_change_pct': round(chg / base * 100, 4) if base else 0,
            'prev_close': round(base, 4),
            'regular_close': round(base, 4),
            'market_state': 'OVERNIGHT',
            'updated_at': now_iso,
        })
    if traded and rows:
        supabase.table('live_prices').upsert(rows, on_conflict='ticker').execute()
    return traded


# ─── Paper-trade fill + intraday stop monitor + MFE/MAE tracker ──────────
# Mirrors India's zerodha_rest_updater_railway.py architecture. On each price
# tick cycle (every POLL_INTERVAL seconds during market hours):
#   1) fill any pending paper_trades at the latest LTP
#   2) close any open paper_trade whose LTP <= current_stop
#   3) update per-trade MFE/MAE high-water marks
# Keeps paper-trade state always-fresh; the nightly paper_trader.py only has
# to handle EOD partials, trails, time stops, equity snapshot, and the daily
# entry scan.

def _expire_pending(tr, today_, reason):
    supabase.table('paper_trades').update({
        'status': 'closed',
        'exit_date': today_.isoformat(),
        'exit_reason': reason,
        'exit_price': None,
        'total_pnl': 0,
        'total_pnl_pct': 0,
        'current_quantity': 0,
        'updated_at': datetime.utcnow().isoformat(),
    }).eq('id', tr['id']).execute()


def _close_paper_at_ltp(tr, ltp):
    """Close an open paper trade at LTP — used when LTP <= current_stop intraday."""
    entry_price = float(tr['entry_price'])
    initial_qty = int(tr['initial_quantity'])
    initial_stop = float(tr['initial_stop'])
    current_qty = int(tr['current_quantity'])
    if current_qty <= 0:
        return
    realised_pnl_before = float(tr.get('realised_pnl') or 0)
    realised_qty_before = int(tr.get('realised_qty') or 0)
    trail_armed = bool(tr.get('trail_armed'))
    breakeven_armed = bool(tr.get('breakeven_armed'))
    partials_taken = int(tr.get('partials_taken') or 0)
    partials = tr.get('partials') or []

    exit_chunk_pnl = (ltp - entry_price) * current_qty
    realised_pnl = realised_pnl_before + exit_chunk_pnl
    realised_qty = realised_qty_before + current_qty

    entry_value = entry_price * initial_qty
    total_pnl_pct = (realised_pnl / entry_value * 100) if entry_value else 0
    risk_per_share = entry_price - initial_stop
    r_mult = ((realised_pnl / initial_qty) / risk_per_share
              if (initial_qty and risk_per_share > 0) else None)

    today_et = datetime.now(et).date()
    try:
        entry_date_ = date.fromisoformat(tr['entry_date'])
        holding_days = trading_days_between(entry_date_, today_et)
    except Exception:
        holding_days = 0

    supabase.table('paper_trades').update({
        'exit_date': today_et.isoformat(),
        'exit_price': round(ltp, 4),
        'exit_reason': 'trail_stop' if trail_armed else 'stop',
        'total_pnl': round(realised_pnl, 2),
        'total_pnl_pct': round(total_pnl_pct, 3),
        'r_multiple': round(r_mult, 3) if r_mult is not None else None,
        'holding_days': holding_days,
        'current_quantity': 0,
        'realised_pnl': round(realised_pnl, 2),
        'realised_qty': realised_qty,
        'partials': partials,
        'partials_taken': partials_taken,
        'breakeven_armed': breakeven_armed,
        'trail_armed': trail_armed,
        'status': 'closed',
        'updated_at': datetime.utcnow().isoformat(),
    }).eq('id', tr['id']).execute()


def fill_pending_paper_trades():
    """Fill any PENDING paper_trades using the latest live_prices tick as the
    D1 entry. Expires rows older than PENDING_MAX_TRADING_DAYS. Idempotent."""
    try:
        resp = (supabase.table('paper_trades').select('*')
                  .eq('status', 'pending').eq('mode', 'paper').execute())
        pending = resp.data or []
        if not pending:
            return 0

        tickers = [r['ticker'] for r in pending]
        prices_resp = (supabase.table('live_prices').select('ticker, price')
                         .in_('ticker', tickers).execute())
        price_map = {r['ticker']: to_float(r.get('price'))
                     for r in (prices_resp.data or [])}

        today_et = datetime.now(et).date()
        filled = 0
        for tr in pending:
            ticker = tr['ticker']
            try:
                scan_date = date.fromisoformat(tr['entry_date'])
                age_td = trading_days_between(scan_date, today_et)

                live_price = price_map.get(ticker)
                if not live_price or live_price <= 0:
                    if age_td > PENDING_MAX_TRADING_DAYS:
                        _expire_pending(tr, today_et, 'fill_expired')
                        print(f"  ⏳ PAPER EXPIRED: {ticker} (age={age_td}td, no live price)")
                    continue

                tier = tr['strategy_tier']
                entry_atr = to_float(tr.get('entry_atr'))
                if not entry_atr or entry_atr <= 0:
                    _expire_pending(tr, today_et, 'fill_rejected_missing_atr')
                    continue

                entry_price = live_price * (1 + SLIPPAGE_BPS / 10_000)
                qty, _, _ = size_position(tier, entry_price, entry_atr)
                if qty == 0:
                    _expire_pending(tr, today_et, 'fill_rejected_position_floor')
                    print(f"  ❌ PAPER FILL REJECT: {ticker} qty=0 @ {entry_price:.2f}")
                    continue

                initial_stop = entry_price - STOP_ATR_MULT * entry_atr
                initial_risk = qty * (entry_price - initial_stop)

                supabase.table('paper_trades').update({
                    'entry_date': today_et.isoformat(),
                    'entry_price': round(entry_price, 4),
                    'initial_quantity': qty,
                    'current_quantity': qty,
                    'entry_value': round(qty * entry_price, 2),
                    'initial_risk': round(initial_risk, 2),
                    'initial_stop': round(initial_stop, 4),
                    'current_stop': round(initial_stop, 4),
                    'status': 'open',
                    'updated_at': datetime.utcnow().isoformat(),
                }).eq('id', tr['id']).execute()
                filled += 1
                print(f"  ✅ PAPER FILL: {ticker} @ {entry_price:.2f} qty={qty} stop={initial_stop:.2f} ({tier})")
            except Exception as e:
                print(f"  ⚠️  Fill failed for {ticker}: {e}")
        return filled
    except Exception as e:
        print(f"⚠️  fill_pending_paper_trades error: {e}")
        return 0


def check_paper_stops():
    """Walk open paper trades, exit at LTP if LTP <= current_stop."""
    try:
        trades_resp = (supabase.table('paper_trades').select('*')
                         .eq('status', 'open').eq('mode', 'paper').execute())
        open_trades = trades_resp.data or []
        if not open_trades:
            return 0

        tickers = [t['ticker'] for t in open_trades]
        prices_resp = (supabase.table('live_prices').select('ticker, price')
                         .in_('ticker', tickers).execute())
        price_map = {r['ticker']: float(r.get('price') or 0)
                     for r in (prices_resp.data or [])}

        closed = 0
        for tr in open_trades:
            ltp = price_map.get(tr['ticker'], 0)
            current_stop = float(tr.get('current_stop') or 0)
            if ltp <= 0 or current_stop <= 0:
                continue
            if ltp > current_stop:
                continue
            try:
                _close_paper_at_ltp(tr, ltp)
                closed += 1
                print(f"  🛑 PAPER STOP: {tr['ticker']} @ {ltp:.2f} (stop={current_stop:.2f}, tier={tr.get('strategy_tier')})")
            except Exception as e:
                print(f"  ⚠️  Failed to close paper trade {tr['ticker']}: {e}")
        return closed
    except Exception as e:
        print(f"⚠️  check_paper_stops error: {e}")
        return 0


def update_paper_excursions():
    """Update max_unrealized_pct / min_unrealized_pct on open paper trades
    whenever the live LTP prints a new extreme. EOD batch (paper_trader.py)
    will fold today's bar_high/bar_low into the same columns."""
    try:
        trades_resp = (supabase.table('paper_trades')
                         .select('id, ticker, entry_price, max_unrealized_pct, min_unrealized_pct')
                         .eq('status', 'open').eq('mode', 'paper').execute())
        open_trades = trades_resp.data or []
        if not open_trades:
            return 0

        tickers = [t['ticker'] for t in open_trades]
        prices_resp = (supabase.table('live_prices').select('ticker, price')
                         .in_('ticker', tickers).execute())
        price_map = {r['ticker']: float(r.get('price') or 0)
                     for r in (prices_resp.data or [])}

        updates = 0
        now_iso = datetime.utcnow().isoformat()
        for tr in open_trades:
            ltp = price_map.get(tr['ticker'], 0)
            entry = float(tr.get('entry_price') or 0)
            if ltp <= 0 or entry <= 0:
                continue
            unr_pct = (ltp - entry) / entry * 100

            stored_max = tr.get('max_unrealized_pct')
            stored_min = tr.get('min_unrealized_pct')
            stored_max = float(stored_max) if stored_max is not None else None
            stored_min = float(stored_min) if stored_min is not None else None

            patch = {}
            if stored_max is None or unr_pct > stored_max:
                patch['max_unrealized_pct'] = round(unr_pct, 3)
            if stored_min is None or unr_pct < stored_min:
                patch['min_unrealized_pct'] = round(unr_pct, 3)
            if not patch:
                continue
            patch['updated_at'] = now_iso
            try:
                supabase.table('paper_trades').update(patch).eq('id', tr['id']).execute()
                updates += 1
            except Exception as e:
                print(f"  ⚠️  Excursion update failed for {tr['ticker']}: {e}")
        return updates
    except Exception as e:
        print(f"⚠️  update_paper_excursions error: {e}")
        return 0


def check_ah_pm_earnings_alerts(phase):
    """During PRE/POST/OVERNIGHT phase, if any held ticker has moved >=
    AH_PM_ALERT_THRESHOLD in extended hours vs prev regular close, INSERT into
    `alerts` table with alert_type='earnings_reaction'. Idempotent within
    AH_PM_ALERT_DEDUPE_HOURS via an existence check on the same
    (ticker, alert_type, alert_date). Overnight moves are dated to their trade
    date (the next day once it's past 21:00 ET).
    """
    if phase not in ('PRE', 'POST', 'OVERNIGHT'):
        return 0
    try:
        # Universe = real holdings only (not paper). Earnings hits matter for
        # capital at risk; paper picks are informational.
        held = (supabase.table('holdings').select('ticker').execute().data or [])
        held_tickers = {h['ticker'] for h in held if h.get('ticker')}
        if not held_tickers:
            return 0

        # Pull current live_prices for held tickers
        prices_resp = (supabase.table('live_prices')
                         .select('ticker, pre_market_price, pre_market_change_pct, '
                                 'post_market_price, post_market_change_pct, prev_close, '
                                 'price, day_change_pct, market_state')
                         .in_('ticker', list(held_tickers)).execute())

        now_et = datetime.now(et)
        trade_day = now_et.date() + timedelta(days=1) if (phase == 'OVERNIGHT' and now_et.hour >= 21) \
            else now_et.date()
        today_iso = trade_day.isoformat()
        logged = 0
        for r in (prices_resp.data or []):
            ticker = r['ticker']
            if phase == 'OVERNIGHT':
                if r.get('market_state') != 'OVERNIGHT':
                    continue
                px = r.get('price'); chg = r.get('day_change_pct')
            elif phase == 'PRE':
                px = r.get('pre_market_price'); chg = r.get('pre_market_change_pct')
            else:
                px = r.get('post_market_price'); chg = r.get('post_market_change_pct')
            if px is None or chg is None:
                continue
            if abs(float(chg)) < AH_PM_ALERT_THRESHOLD:
                continue

            # Dedupe: skip if we already logged an earnings_reaction for this
            # ticker today (or within DEDUPE_HOURS).
            existing = (supabase.table('alerts')
                          .select('id')
                          .eq('ticker', ticker)
                          .eq('alert_type', 'earnings_reaction')
                          .eq('alert_date', today_iso)
                          .limit(1).execute())
            if existing.data:
                continue

            direction = 'up' if float(chg) > 0 else 'down'
            try:
                supabase.table('alerts').insert({
                    'ticker': ticker,
                    'alert_type': 'earnings_reaction',
                    'alert_date': today_iso,
                    'direction': direction,
                    'close': round(float(px), 4),
                    'metadata': {
                        'move_pct': round(float(chg), 3),
                        'market_state': phase,
                        'prev_regular_close': float(r.get('prev_close') or 0),
                        'detected_at': datetime.utcnow().isoformat(),
                    },
                }).execute()
                logged += 1
                arrow = '↑' if direction == 'up' else '↓'
                print(f"  📣 EARNINGS REACTION: {ticker} {arrow}{abs(float(chg)):.2f}% ({phase}) @ {float(px):.2f}")
            except Exception as e:
                print(f"  ⚠️  Failed to log alert for {ticker}: {e}")
        return logged
    except Exception as e:
        print(f"⚠️  check_ah_pm_earnings_alerts error: {e}")
        return 0


def main():
    print('=' * 60)
    print('YAHOO LIVE PRICE UPDATER - Railway worker')
    print('=' * 60)
    session = requests.Session()
    session.headers.update({'User-Agent': UA})

    tickers = None
    last_session_date = None
    last_ticker_refresh = 0.0
    # Overnight prices only exist on Yahoo's websocket, and the chart endpoint
    # can lag pre/post-market by hours, so the stream runs through every
    # extended phase and is shut for the regular session and the closed hours.
    stream = PriceStream()
    stream_on = False
    STREAM_PHASES = ('PRE', 'POST', 'OVERNIGHT')

    while True:
        try:
            now = datetime.now(et)
            phase = current_session_phase()

            if stream_on and phase not in STREAM_PHASES:
                stream.stop()
                stream_on = False
                print('stream: stopped (extended session over)')

            # Stream during regular, pre/post-market and the overnight session.
            # Sleep only in the 20-21 ET break, Friday night and weekends.
            # Paper-trader hooks are still gated on REGULAR phase below.
            if phase == 'CLOSED':
                print(f'{phase} - {now:%Y-%m-%d %H:%M %Z} - waiting...')
                time.sleep(60)
                continue

            # New session — (re)load the ticker set. Use the date when we first
            # see PRE (start of trading day) rather than REGULAR so we have the
            # universe ready for 4 AM ticks.
            if last_session_date != now.date():
                print(f'\n=== New market day: {now.date()} ({phase}) ===')
                tickers = get_streaming_tickers()
                print(f'Streaming {len(tickers)} tickers')
                last_session_date = now.date()
                last_ticker_refresh = time.time()

            # Periodic ticker refresh — picks up new holdings/paper-trades intraday.
            if time.time() - last_ticker_refresh > TICKER_REFRESH:
                refreshed = get_streaming_tickers()
                if refreshed != tickers:
                    added = sorted(refreshed - tickers)
                    dropped = sorted(tickers - refreshed)
                    if added:
                        print(f'+ added tickers: {added}')
                    if dropped:
                        print(f'- dropped tickers: {dropped}')
                    tickers = refreshed
                last_ticker_refresh = time.time()

            if phase in STREAM_PHASES:
                stream.start(tickers)      # no-op restart; keeps subscriptions current
                if not stream_on:
                    stream_on = True
                    # Give the first ticks a moment to arrive before writing.
                    time.sleep(10)

            n = fetch_and_update_prices(session, tickers, phase,
                                        stream if phase in STREAM_PHASES else None)

            # Paper-trader functions: REGULAR phase ONLY (India parity — algo
            # never acts on PM/AH prices, those are display-only on the dashboard).
            filled = stopped = excursions = 0
            if phase == 'REGULAR' and n > 0:
                filled = fill_pending_paper_trades()
                stopped = check_paper_stops()
                excursions = update_paper_excursions()

            # Earnings-reaction alerts on real holdings outside regular hours
            ah_alerts = 0
            if phase in ('PRE', 'POST', 'OVERNIGHT') and n > 0:
                ah_alerts = check_ah_pm_earnings_alerts(phase)

            suffix_parts = []
            if filled:     suffix_parts.append(f'filled_paper={filled}')
            if stopped:    suffix_parts.append(f'stopped_paper={stopped}')
            if excursions: suffix_parts.append(f'excursions={excursions}')
            if ah_alerts:  suffix_parts.append(f'ah_alerts={ah_alerts}')
            suffix = (', ' + ', '.join(suffix_parts)) if suffix_parts else ''
            print(f'{now:%H:%M:%S} ET [{phase}] - updated {n}/{len(tickers)} prices{suffix}')

            # Slower polling outside regular session — PM/AH liquidity is thin and
            # there's no point hammering Yahoo every 15s for sparse ticks.
            # Overnight with no prints (Yahoo not carrying the session, or
            # nothing traded yet): look again in 5 minutes, not every minute.
            if phase == 'REGULAR':
                interval = POLL_REGULAR
            elif phase == 'OVERNIGHT' and n == 0:
                interval = POLL_OVERNIGHT_IDLE
            else:
                interval = POLL_EXTENDED
            time.sleep(interval)

        except KeyboardInterrupt:
            print('\nShutting down.')
            break
        except Exception as e:
            print(f'ERROR in main loop: {e} - retrying in 30s')
            time.sleep(30)


if __name__ == '__main__':
    main()
