"""
Charting
=====================
The shared chart-building code behind every price chart in this project -
Trade Analyzer, the Shortlist page, and the Daily Report all call
into this module, so a chart looks and behaves the same everywhere and a
fix/improvement only has to happen in one place.

VISUAL STYLE: modeled on a DeepVue chart screenshot the user shared - a
dark theme, muted blue/pink candles, a volume panel, a watermark, and
colored right-edge price badges. The exact colors below were sampled
directly from that screenshot (not run through this project's usual
color-accessibility validator, since matching a specific reference image
was the point here, not picking new colors from scratch).

An "entry point" in this file means a dict describing where a position was
opened (and, if the trade is already closed, where it was exited):
    {"entry_date": datetime, "buy_price": float,
     "exit_date": datetime or None, "sell_price": float or None}
Trade Analyzer passes both (a closed trade); the Shortlist page and the
Daily Report pass entry-only dicts (exit_date/sell_price = None),
since those positions haven't been sold yet.
"""

import base64
import hashlib
import json
import math
import re
import time
from datetime import date, timedelta
from datetime import time as dtime
from pathlib import Path

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
import yfinance as yf
from yfinance.exceptions import YFRateLimitError
import plotly.graph_objects as go
from plotly.subplots import make_subplots

import database
import timeutil

# A real bidirectional custom component (see chart_component/index.html) -
# not a plain st.iframe embed, which can only receive data FROM Python.
# Drawing tools need the opposite direction too (what did you draw, so it
# can be saved), which only a properly declared component supports.
# `path` serves that folder's files as-is (no separate dev server or
# build step needed - just static files), so it works the same locally
# and once deployed.
_CHART_COMPONENT_DIR = Path(__file__).parent / "chart_component"
_chart_component = components.declare_component("trading_journal_chart", path=str(_CHART_COMPONENT_DIR))

# These stay separate from the chart's own candle colors below - they're
# used for *trade outcome* meaning elsewhere (win/loss stat tiles,
# entry/exit markers), which is a different thing from which way one
# day's candle moved. Don't repaint these to match the candle colors.
# Built-in defaults - see win_loss_color() below for the customizable
# version every call site in the app actually uses.
GOOD_COLOR = "#0ca30c"
CRITICAL_COLOR = "#d03b3b"
MUTED_COLOR = "#898781"


@st.cache_data(ttl=300, show_spinner=False)
def _load_trade_colors():
    """
    Cached read of the saved win/loss color override (see database.
    get_trade_colors()) - win_loss_color() below calls this on every
    use, so it's cached the same way _load_accent_color() caches its
    own read. Cached 5 minutes; clear_trade_colors_cache() is called
    right after a save/reset on the Settings page so the CURRENT
    session sees the change immediately.
    """
    conn = database.get_connection()
    return database.get_trade_colors(conn)


def clear_trade_colors_cache():
    """Clears the cached win/loss color read - call right after saving
    or resetting it on the Settings page (see _load_trade_colors())."""
    _load_trade_colors.clear()


def win_loss_color(is_win):
    """
    Returns the (possibly customized) color for a gain (is_win=True) or
    a loss (is_win=False) - the single thing every stat tile, chart
    marker, and bar in the app that colors by trade outcome should call,
    instead of picking between GOOD_COLOR/CRITICAL_COLOR directly. Falls
    back to those same built-in constants until a custom pair is saved
    on the Settings page (see database.get_trade_colors()/
    save_trade_colors()).
    """
    colors = _load_trade_colors()
    if is_win:
        return colors["good"] or GOOD_COLOR
    return colors["critical"] or CRITICAL_COLOR

# The chart's own theme, modeled on the user's thinkorswim SQQQ
# screenshot and a second screenshot with a soft background gradient
# (both saved 2026-12-04). The background is a top-to-bottom gradient -
# pale mint, through pale yellow, to pale peach - drawn by
# add_gradient_background() below. The candle and arrow colors were
# sampled pixel-for-pixel from the first screenshot; the gradient stops
# were sampled from the second; the text/gridline colors are matched by
# eye (thin, anti-aliased lines don't sample cleanly).
#
# Plotly can't use a gradient as a plain background COLOR, so
# CHART_BACKGROUND is the flat middle-of-the-gradient yellow - used
# wherever a single color is needed (PDF page backgrounds, hover-label
# boxes, the chart component's fallback behind the chart).
GRADIENT_STOPS = [
    (0.00, "#cbe5e1"), (0.30, "#d9e7c8"), (0.55, "#ede8b0"),
    (0.80, "#f0dcab"), (1.00, "#efd0a8"),
]
CHART_BACKGROUND = "#ede8b0"
GRIDLINE_COLOR = "rgba(30, 70, 32, 0.12)"  # a faint dark-green tint that works on any part of the gradient
CHART_TEXT_COLOR = "#1e4620"  # dark green, like the screenshot's labels
WATERMARK_COLOR = "rgba(30, 70, 32, 0.10)"
BADGE_TEXT_COLOR = "#ffffff"

# Volume bar colors - dark blue for an up day, purple for a down day
# (exactly the screenshot's two colors). These two are the ONE place the
# up/down colors are written down...
VOLUME_UP_COLOR = "#000099"
VOLUME_DOWN_COLOR = "#990099"

# ...and the candlesticks simply copy them, so a candle and the volume
# bar under it can never drift apart into different colors.
UP_CANDLE_COLOR = VOLUME_UP_COLOR
DOWN_CANDLE_COLOR = VOLUME_DOWN_COLOR

# Buy/sell arrows and their price ticks - the screenshot's bright green
# up-arrow for a buy and coral-red down-arrow for a sell. Fixed buy-vs-sell
# colors, not win/loss colors (same convention as GOOD_COLOR/CRITICAL_COLOR
# on the price lines).
BUY_ARROW_COLOR = "#00c531"
SELL_ARROW_COLOR = "#ff4040"

# The hover crosshair - a dark, subtle dotted line (a white one would
# vanish against the light mustard background).
SPIKE_COLOR = "rgba(0, 0, 0, 0.35)"
SPIKE_DASH = "dot"

# Default colors offered for each moving average you type in, assigned in
# this fixed order - just a starting point, since the interactive toolbar
# also lets you override any of them with your own color picker. The
# first three follow the screenshot's own moving-average lines (teal-cyan,
# red, green); the rest are darker versions of the old palette, since the
# light ones would wash out against the mustard background. ONLY price
# charts use this - CATEGORICAL_PALETTE below is still the app's general
# color list (equity curve, accent color, etc.).
MA_PALETTE = [
    "#1f9bb8", "#e03a3a", "#1f8a1f", "#f08a00",
    "#6a4fc9", "#b3234f", "#2f2f2f", "#8a4a12",
]

# The app's general-purpose categorical colors (the first is also the
# default accent color) - unchanged by the chart re-theme above.
CATEGORICAL_PALETTE = [
    "#2375f4", "#009246", "#f89f1b", "#afebf2",
    "#9085e9", "#e66767", "#d55181", "#d95926",
]

# Sent to chart_component/index.html on every render (see its own
# applyTheme()) so its CSS/JS theme colors come from these Python
# constants instead of a second copy hand-kept-in-sync inside that
# static file - this project's actual single source of chart theme
# truth is this module, not the HTML.
_COMPONENT_THEME_COLORS = {
    "bg": CHART_BACKGROUND,
    "text": CHART_TEXT_COLOR,
    "grid": GRIDLINE_COLOR,
    "accent": CATEGORICAL_PALETTE[0],
    "good": GOOD_COLOR,
    "critical": CRITICAL_COLOR,
}


@st.cache_data(ttl=300, show_spinner=False)
def _load_accent_color():
    """
    Cached read of the saved chart accent color override (see database.
    get_accent_color()/pages/5_Settings.py) - _component_theme_colors()
    below calls this on every chart render, so it's cached the same way
    nav.py's own _load_background_image() caches the (also read on
    every page) background image. Cached 5 minutes; clear_accent_color_
    cache() is called right after a save/reset on the Settings page so
    the CURRENT session sees the change immediately.
    """
    conn = database.get_connection()
    return database.get_accent_color(conn)


def clear_accent_color_cache():
    """Clears the cached accent color read - call right after saving or
    resetting it on the Settings page (see _load_accent_color())."""
    _load_accent_color.clear()


def _component_theme_colors():
    """
    Colors sent to chart_component/index.html on every render (see
    render_interactive_chart() below). Only `accent` is ever different
    from _COMPONENT_THEME_COLORS' fixed defaults - it's the one part of
    this app's look that's user-customizable (Settings page), since
    native Streamlit widgets elsewhere can't be recolored per-session,
    only this custom component's own CSS can.
    """
    colors = dict(_COMPONENT_THEME_COLORS)
    accent = _load_accent_color()
    if accent:
        colors["accent"] = accent
    return colors

# Timeframes offered, and the default VISIBLE calendar-day window when
# the chart first opens (30 Min 5 days, Hourly 15, Daily 120, Weekly
# ~2 years, Monthly a year) - a coarser timeframe needs much more of a window to
# show a meaningful number of bars. There's no user-adjustable slider for
# this anymore - scroll-to-zoom on the chart itself replaces it. This is
# NOT how much data gets fetched - see FETCH_BUFFER_MULTIPLIER below -
# just what's shown by default before you zoom/pan.
TIMEFRAMES = {
    # 30 Min's padding is deliberately smaller than Hourly's - Yahoo
    # Finance hard-caps 30-minute data at 60 days back from TODAY (all
    # or nothing, not a graceful truncation - confirmed directly), and
    # this padding feeds into how far back the fetch window reaches
    # (see FETCH_BUFFER_MULTIPLIER/LOOKBACK_DAYS_PER_PERIOD below), so
    # too generous a number here makes 30-min charts go completely
    # empty for any trade older than just a week or two. Kept at 5
    # (rather than a wider default window) specifically to prioritize
    # how OLD a trade can still be and show something at all - 5 keeps
    # a trade up to ~39 days old inside that 60-day budget (~30 days at
    # 8, the value this was briefly bumped to and then reverted from).
    # Hourly has a much bigger 730-day budget, so 15 there is no risk.
    "30 Min": ("30m", 5),
    "Hourly": ("1h", 15),
    "Daily": ("1d", 120),
    "Weekly": ("1wk", 720),
    "Monthly": ("1mo", 365),
}

# The reverse lookup - which human-readable label goes with each yfinance
# interval string - used by the live summary line above the chart.
INTERVAL_LABELS = {interval: label for label, (interval, _days) in TIMEFRAMES.items()}

# Actual fetched history is this many times wider than the default
# visible window above, so there's real data to scroll/zoom into on
# either side rather than hitting a hard, empty edge immediately.
FETCH_BUFFER_MULTIPLIER = 3

# How many extra calendar days of history to fetch BEFORE the visible
# window, per moving-average period, so the longest selected average
# already has a full window of real data by the time the chart starts
# (otherwise its line would only "warm up" partway through the chart).
# Rough calendar-days-per-bar for each timeframe, with some buffer for
# weekends/holidays/off-hours.
LOOKBACK_DAYS_PER_PERIOD = {"30m": 0.125, "1h": 0.25, "1d": 1.6, "1wk": 8, "1mo": 32}

# How many blank candle-widths of room to leave after the last real bar
# when a chart first opens, so it doesn't sit jammed against the right
# edge - a fixed CANDLE count rather than a fixed number of days, since
# how many calendar days that works out to varies a lot by timeframe
# (10 daily candles is 2 weeks; 10 monthly candles is most of a year).
RIGHT_MARGIN_CANDLES = 10


def right_margin_timedelta(interval):
    """The extra calendar-day span RIGHT_MARGIN_CANDLES actually works
    out to for a given interval - add this to whatever a chart's own
    visible_end would otherwise be. Reuses LOOKBACK_DAYS_PER_PERIOD's
    existing calendar-days-per-bar figures rather than a second set of
    numbers that could drift out of sync with those."""
    return timedelta(days=RIGHT_MARGIN_CANDLES * LOOKBACK_DAYS_PER_PERIOD[interval])

# Used by the Daily Report, which has no interactive toolbar to
# pull settings from - a plain, consistent snapshot for every ticker.
DEFAULT_SETTINGS = {
    "chart_type": "Candlestick",
    "price_scale": "Linear",
    "up_color": UP_CANDLE_COLOR,
    "down_color": DOWN_CANDLE_COLOR,
    "line_color": None,
    "ma_periods": [20, 50],
    "ma_colors": {20: MA_PALETTE[0], 50: MA_PALETTE[1]},
    "ma_type": "SMA",
    "overlay_symbol": None,
    "overlay_color": None,
}

# The archived Logbook snapshot always shows this many of the most
# recent TRADING days ending today, regardless of when it's generated
# (a Save-button click, or the nightly fallback job) - a fixed window
# so entries are visually comparable day to day, not whatever
# timeframe/padding the interactive chart happened to be set to at that
# moment. Converted to calendar days using the same trading-day ratio
# as LOOKBACK_DAYS_PER_PERIOD.
ARCHIVE_VISIBLE_TRADING_DAYS = 110

# Extra blank space added after today's candle, as a fraction of
# ARCHIVE_VISIBLE_TRADING_DAYS, so today doesn't sit jammed right against
# the right edge. Was 1/3 (~2 empty months trailing off the chart) until
# the user asked for just a little breathing room instead, once that
# much blank space started showing up in tweeted chart images - 1/12
# gives about 8% extra width, e.g. 110 real candles plus ~9 blank ones
# puts today at 110/119, about 92%.
ARCHIVE_RIGHT_MARGIN_FRACTION = 1 / 12


def parse_ma_periods(text):
    """Turns something like "20, 50, 200" into [20, 50, 200], ignoring
    blanks, non-numbers, zero/negative numbers, and duplicates."""
    periods = []
    for part in text.split(","):
        part = part.strip()
        if part.isdigit() and int(part) > 0 and int(part) not in periods:
            periods.append(int(part))
    return sorted(periods)


def warm_price_cache_for_symbol(symbol):
    """
    Fetches 5 years of daily history for `symbol` and stores it in the
    persistent price_cache table (see database.save_cached_price_history()),
    tagged with today's date. Called by warm_price_cache.py (a scheduled
    job, shortly after market close) for every tracked symbol, and
    immediately when a new ticker is added to a watchlist (see
    pages/2_Shortlist.py) - either way, the point is that by the time a
    chart actually gets opened, fetch_history() can serve it from here
    instead of a live Yahoo Finance call.

    5 years is comfortably wider than any realistic entry date this
    project's account history would have, so fetch_history()'s own
    `fetch_start` (which reaches further back than what's visible, for
    scroll buffer) is virtually always covered. If some rarer case ever
    needs further back than that, fetch_history() just falls back to a
    live fetch for that one case, same as before this cache existed.

    Skips writing anything if the fetch doesn't actually reach through
    today - a run before today's close (a manual test, or the scheduled
    job somehow firing early) would otherwise tag yesterday's data as
    "fresh for today," and _daily_history_from_cache() would then keep
    serving that stale snapshot for the rest of the day even after
    today's real close becomes available, with nothing left to correct
    it. Leaving the old cache row (or no row) alone here just means
    fetch_history() falls back to a live fetch, same as before this
    symbol was ever cached.

    Returns "ok" if it was cached. Otherwise returns a short reason why
    not, so callers can tell "Yahoo Finance itself couldn't be reached"
    apart from "the data just isn't ready yet" instead of lumping both
    into one generic failure (this used to be a plain True/False,
    which meant a rate-limit or network error showed the user the same
    misleading "not finalized yet" message as genuinely-incomplete
    data - see history_error_message() above for the same distinction
    fetch_history() already makes):
    - "rate_limited": Yahoo Finance is temporarily blocking requests.
    - "fetch_failed": some other network/API problem.
    - "no_data": Yahoo Finance has no data at all for this symbol
      (delisted, bad ticker, etc.).
    - "not_ready": the most recent trading day's close isn't in the
      data yet, or has incomplete Open/High/Low/Close values.
    Callers print/skip accordingly rather than treating any of these
    as fatal.
    """
    history = None
    for attempt in range(2):
        try:
            history = yf.Ticker(symbol).history(period="5y", interval="1d")
            break
        except YFRateLimitError:
            # A rate limit often clears within a couple seconds, so
            # one retry after a short pause is worth it before giving
            # up and asking the user to click the button again later.
            if attempt == 0:
                time.sleep(2)
                continue
            return "rate_limited"
        except Exception:
            return "fetch_failed"

    if history.empty:
        return "no_data"

    history.index = history.index.tz_localize(None)
    expected_day = timeutil.expected_last_trading_day()
    if history.index[-1].date() != expected_day:
        return "not_ready"

    # Yahoo Finance sometimes reports a day's Volume before that same
    # day's Open/High/Low/Close are actually finalized - a real gap
    # that used to make the interactive chart's most recent candle
    # fail to render (see chart_component/index.html's handling of a
    # null OHLC point). Refusing to cache a bar with that gap here
    # means today's row only ever gets written once Yahoo's own data
    # is actually complete, instead of permanently locking in an
    # incomplete snapshot as "fresh for today" the first time this
    # runs after a market close.
    last_bar = history.iloc[-1]
    if last_bar[["Open", "High", "Low", "Close"]].isna().any():
        return "not_ready"

    # Tagged with the TRADING DAY this fetch covers (expected_day),
    # not timeutil.today_eastern() - see expected_last_trading_day()'s
    # own docstring for why using the literal calendar day here used
    # to silently break this cache for days at a time whenever this
    # scheduled job's actual run landed after midnight Eastern.
    #
    # _json_safe() here is the same fix _chart_component's own payload
    # already needed (see that function's docstring) - a real
    # production bug this is the OTHER half of: the "today's bar must
    # be non-NaN" check just above only looks at the single MOST RECENT
    # bar, but a stray NaN Open/High/Low/Close can sit anywhere in the
    # 5 years of history Yahoo Finance returns (a halted session, a
    # delisting/relisting gap, or some other historical data hole) -
    # confirmed for real against SCCO. json.dumps() (what psycopg2's
    # Json() wrapper uses under the hood to write the `history` jsonb
    # column below) happily emits a bare `NaN` token for a float NaN,
    # which isn't valid JSON by the actual spec - Postgres's own JSON
    # parser rejects the whole INSERT outright (InvalidTextRepresentation:
    # "Token 'NaN' is invalid"), which used to mean adding a ticker to a
    # watchlist could fail with a raw database error the instant its
    # history happened to contain one bad historical bar, nothing to do
    # with today's data at all.
    history_dict = _json_safe({
        "dates": [d.date().isoformat() for d in history.index],
        "open": history["Open"].tolist(),
        "high": history["High"].tolist(),
        "low": history["Low"].tolist(),
        "close": history["Close"].tolist(),
        "volume": history["Volume"].tolist(),
    })
    conn = database.get_connection()
    database.save_cached_price_history(conn, symbol, history_dict, expected_day)
    return "ok"


def _daily_history_from_cache(symbol, needed_start):
    """
    Returns a daily-interval DataFrame (Open/High/Low/Close/Volume,
    shaped exactly like a live yfinance fetch) from the persistent
    price_cache table, or None if there's nothing usable there - no
    cached row at all, it doesn't cover the most recent expected
    trading day, or it doesn't reach back as far as `needed_start`
    (fetch_history()'s own `fetch_start`). A None return means "fall
    back to a live fetch," same as if this cache didn't exist.

    Compares against timeutil.expected_last_trading_day() rather than
    timeutil.today_eastern() - the cached row is tagged with the
    TRADING DAY it covers (see warm_price_cache_for_symbol()), which on
    a Saturday/Sunday is still Friday, not the literal weekend date.
    Comparing against literal "today" here would make a perfectly
    current weekend cache look stale and force a needless live fetch.

    Doesn't separately re-check that the cache includes the most
    recent close - warm_price_cache_for_symbol() already guarantees
    that by refusing to write anything unless its fetch actually
    reached through the expected trading day, so a matching
    `fetched_for_date` here always has that close in it. That split is
    what avoids re-litigating Yahoo's own publish timing on every
    chart load: a warm run before today's close just skips writing
    (leaving whatever's here, or nothing), rather than this function
    having to guess whether a same-day row is trustworthy.
    """
    conn = database.get_connection()
    cached = database.get_cached_price_history(conn, symbol)
    if cached is None or cached["fetched_for_date"] != timeutil.expected_last_trading_day():
        return None

    hist = cached["history"]
    if not hist["dates"]:
        return None

    df = pd.DataFrame({
        "Open": hist["open"], "High": hist["high"], "Low": hist["low"],
        "Close": hist["close"], "Volume": hist["volume"],
    }, index=pd.to_datetime(hist["dates"]))

    if df.index.min() > pd.Timestamp(needed_start):
        return None  # doesn't reach back far enough

    return df


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_history(symbol, fetch_start, display_start, display_end, interval, ma_periods, ma_type="SMA"):
    """
    Fetches price history from `fetch_start` (which includes extra lookback
    for moving averages) through `display_end`, computes any requested
    moving averages, then trims back down to `display_start` so the chart
    only shows the intended window. Returns an empty DataFrame if no data
    was found (symbol invalid/delisted, Yahoo Finance has no data for the
    range, or the request failed/got rate-limited) - callers are
    responsible for handling that case. When the empty DataFrame is due to
    a rate limit specifically, `.attrs["error"] = "rate_limited"` is set on
    it, so history_error_message() below can explain that accurately
    instead of implying the symbol itself is bad.

    `ma_type` is "SMA" (a plain rolling average - the default, and what
    ma_strategy.py's MA Stop Rule always asks for regardless of this
    app's chart display preference) or "EMA" (an exponential moving
    average, which weights recent closes more heavily instead of
    treating every day in the window equally).

    Cached for an hour (matching fetch_daily_closes()'s own reasoning):
    the fetched range is almost entirely PAST days, which never change,
    plus one still-moving "today" candle. Without this, every rerun of
    a page showing a chart - not just switching tickers, but ANY
    interaction on the same one (a drawing, a Chart Settings tweak, even
    just the Journal Session's own internal reruns) - re-fetched the
    exact same data from Yahoo Finance from scratch. That's what made
    stepping through a guided Journal Session feel slow: every single
    ticker paid a full live fetch, one at a time, with nothing reused
    even for a ticker you'd just been looking at seconds before.

    For the Daily interval specifically, this ALSO checks the
    persistent price_cache table (see warm_price_cache_for_symbol())
    before ever calling Yahoo Finance - warmed shortly after market
    close and whenever a new ticker is added to a watchlist, so even
    the very FIRST time this hour's st.cache_data is empty for a given
    symbol (e.g. the first chart you open in an evening Journal
    Session), there's still a good chance this doesn't hit the network
    at all. 30 Min/Hourly/Weekly/Monthly aren't pre-warmed - Daily is
    the default view (see TIMEFRAMES), so it covers the common case
    without the warming job needing to fetch several times as much per
    symbol.
    """
    history = None
    if interval == "1d":
        history = _daily_history_from_cache(symbol, fetch_start)

    if history is None:
        # One retry after a short pause on a rate limit, same as
        # warm_price_cache_for_symbol()'s own retry - a real production
        # bug this mirrors: nightly_archive.py runs its whole archive
        # TWICE back-to-back in the same job (the user's own account,
        # then immediately the friend's - see nightly_archive.yml),
        # with no pause between them. If the first run leaves Yahoo
        # Finance's rate limit still cooling down, the second run's
        # live fetches (for any symbol the persistent cache didn't
        # already cover) used to give up on the very first 429 with no
        # retry at all - silently skipping every one of the friend's
        # charts for the night (archiving.archive_ticker() treats an
        # empty history the same as "no data," not an error worth
        # surfacing) even though the whole script still exited
        # successfully and still emailed a report, just with nothing in
        # it. A single retry gives that cooldown window a chance to
        # pass instead.
        for attempt in range(2):
            try:
                history = yf.Ticker(symbol).history(start=fetch_start, end=display_end, interval=interval)
                break
            except YFRateLimitError:
                if attempt == 0:
                    time.sleep(2)
                    continue
                empty = pd.DataFrame()
                empty.attrs["error"] = "rate_limited"
                return empty
            except Exception:
                return pd.DataFrame()

        if history.empty:
            return history

        # yfinance returns timezone-aware dates; the rest of this project's
        # dates are plain (timezone-less), so this lines them up.
        history.index = history.index.tz_localize(None)

        # A REAL BUG lived here: Yahoo can report a trailing day with
        # Volume filled in but Open/High/Low/Close still NaN (that day's
        # session not finalized yet) - warm_price_cache_for_symbol()
        # already refuses to cache a bar like that, but THIS live-fetch
        # path (used for any symbol not yet in the persistent cache - a
        # ticker just added to a watchlist, most commonly) never applied
        # the same guard. The NaN survives Plotly's own JSON encoding
        # (fig.to_json() turns it into a valid `null`, so nothing
        # crashes), but a null OHLC point just doesn't draw a candle -
        # which reads as "the chart is missing its most recent day(s)"
        # instead of cleanly ending at the last complete one. Confirmed
        # live against CRWD (added to a watchlist today): its most
        # recent row was NaN, and the day before that was missing from
        # Yahoo's data entirely - a real upstream gap this can't fix,
        # but the chart should still end cleanly at the last good day
        # instead of showing a dangling incomplete one.
        while not history.empty and history.iloc[-1][["Open", "High", "Low", "Close"]].isna().any():
            history = history.iloc[:-1]
    else:
        # From the persistent cache, which always runs through today -
        # trim the top end down to what THIS call actually asked for
        # (display_end can be earlier, e.g. mid-history for a closed
        # trade in Trade Analyzer).
        history = history[history.index <= display_end]

    for period in ma_periods:
        if ma_type == "EMA":
            # adjust=False matches how every other charting platform
            # computes an EMA (a simple recursive weighted average) -
            # adjust=True (pandas' own default) instead re-weights the
            # whole series every time using all history since the start
            # of the fetched data, which shifts the EMA's values
            # depending on how far back `fetch_start` happened to reach.
            history[f"MA{period}"] = history["Close"].ewm(span=period, adjust=False).mean()
        else:
            history[f"MA{period}"] = history["Close"].rolling(period).mean()

    return history[history.index >= display_start]


def history_error_message(history, symbol):
    """
    A plain-language explanation for why fetch_history() came back
    empty for `symbol` - distinguishes Yahoo Finance rate-limiting
    (transient, worth retrying in a bit) from every other reason
    (probably a bad or delisted ticker), using the "error" tag
    fetch_history() attaches to the empty DataFrame via .attrs.
    """
    if history.attrs.get("error") == "rate_limited":
        return (
            f"Yahoo Finance is rate-limiting requests right now, so {symbol}'s "
            "price data couldn't be fetched. Wait a minute or two and try again."
        )
    return (
        f"No price data found for {symbol} in this date range. "
        "It may be delisted, or Yahoo Finance may not have data for it."
    )


def _compute_rangebreaks(history, interval):
    """
    Returns Plotly x-axis "rangebreaks" that hide non-trading gaps -
    weekends, holidays, and (for intraday data) overnight hours - so
    candles/bars sit next to each other instead of leaving a visible
    blank stretch on the chart for every day the market was closed.

    Weekends are hidden for every interval. For daily bars, any other
    missing weekday (a holiday) is found by comparing the full business-day
    range against the dates actually present in `history` - computed fresh
    from the real data each time, rather than maintaining a holiday
    calendar by hand. For intraday bars (Hourly, 30 Min), the hours
    outside roughly 9:30am-4pm are hidden too, since a trading day is
    only open part of each day.
    """
    breaks = [dict(bounds=["sat", "mon"])]

    if interval == "1d" and len(history) > 1:
        all_weekdays = pd.bdate_range(history.index.min(), history.index.max())
        missing = all_weekdays.difference(history.index)
        if len(missing) > 0:
            # Plotly/kaleido's JSON serialization can't handle pandas
            # Timestamp objects directly - plain datetimes only.
            breaks.append(dict(values=list(missing.to_pydatetime())))
    elif interval in ("1h", "30m"):
        breaks.append(dict(bounds=[16, 9.5], pattern="hour"))

    return breaks


def price_near_date(history, target_date):
    """
    Returns the closing price on the first available trading day on or
    after `target_date` (falling back to the last available close if
    `target_date` is after every row in `history`). Used to place a
    marker for a watchlist ticker, which has no real trade price of its
    own to plot - just the date it was added to the list.
    """
    on_or_after = history[history.index >= target_date]
    if not on_or_after.empty:
        return on_or_after["Close"].iloc[0]
    return history["Close"].iloc[-1]


@st.cache_data(ttl=60, show_spinner=False)
def warm_earnings_cache_for_symbol(symbol):
    """
    Looks up `symbol`'s next earnings date via yfinance and stores it in
    the persistent earnings_cache table (see
    database.save_cached_next_earnings_date()). Called by
    warm_price_cache.py in the same once-a-day, paced loop that already
    warms price history for every tracked symbol, so the Journal
    Session's "earnings within 10 days" badge (see build_figure()) reads
    an already-warm value instead of making its own live Yahoo Finance
    call during the session.

    Returns "ok" (cached something, possibly a NULL "no known upcoming
    date"), "rate_limited", or "fetch_failed" - same shape as
    warm_price_cache_for_symbol() so the caller can print/skip
    accordingly instead of treating every non-success the same way.
    """
    earnings = None
    for attempt in range(2):
        try:
            earnings = yf.Ticker(symbol).get_earnings_dates(limit=12)
            break
        except YFRateLimitError:
            # Same one-retry-after-a-short-pause approach as
            # warm_price_cache_for_symbol() - a rate limit often clears
            # within a couple seconds.
            if attempt == 0:
                time.sleep(2)
                continue
            return "rate_limited"
        except Exception:
            return "fetch_failed"

    conn = database.get_connection()
    if earnings is None or earnings.empty:
        # Not every symbol has upcoming earnings data (ETFs, for
        # instance) - caching a NULL here (rather than leaving no row at
        # all) still means "don't show the badge", same as a real date
        # more than 10 days out would.
        database.save_cached_next_earnings_date(conn, symbol, None)
        return "ok"

    # get_earnings_dates() returns both past and future estimated
    # dates in one DataFrame, not necessarily in a convenient order -
    # so this just filters for anything today-or-later and takes the
    # soonest, rather than trusting row order.
    index = earnings.index.tz_localize(None) if earnings.index.tz is not None else earnings.index
    today = timeutil.today_eastern()
    upcoming = sorted(d.date() for d in index if d.date() >= today)
    database.save_cached_next_earnings_date(conn, symbol, upcoming[0] if upcoming else None)
    return "ok"


def next_earnings_badge_info(conn, symbol, within_days=10):
    """
    Returns {"date": "YYYY-MM-DD", "days_until": N} if `symbol` has a
    cached next earnings date within `within_days` days from now
    (inclusive, never in the past), or None otherwise - the None case
    covers "no cached date," "no known upcoming earnings," and "earnings
    are further out than within_days" all the same way, since all three
    mean the same thing to a caller: don't show the badge.
    """
    next_date = database.get_cached_next_earnings_date(conn, symbol)
    if next_date is None:
        return None
    days_until = (next_date - timeutil.today_eastern()).days
    if not (0 <= days_until <= within_days):
        return None
    return {"date": next_date.isoformat(), "days_until": days_until}


# Hypothetical account allocations the Plan Entry/Plan Stop boxes (see
# pages/2_Shortlist.py's render_journal_box()) show equity risk for -
# there's no shares/position-size input, so "equity % loss" is shown as
# a small table of "if this were N% of my account" scenarios instead of
# one real number tied to an actual position size.
PLAN_ALLOCATION_PCTS = (10, 20, 30)


def plan_risk_metrics(entry_price, stop_price):
    """
    Turns a watchlist ticker's planned entry/stop prices into risk
    numbers for the Plan Entry/Plan Stop boxes, or None if either price
    is missing or `entry_price` isn't positive (nothing meaningful to
    divide by).

    `price_loss_pct` is direction-agnostic - plain |entry - stop| /
    entry - since a watchlist idea has no LONG/SHORT of its own yet
    (unlike an open position), so this works whether the plan is "buy
    above, stop below" or the reverse, without needing a direction
    toggle.

    `equity_loss_pcts` is {allocation%: equity_loss%} for each of
    PLAN_ALLOCATION_PCTS - "if this position were N% of my account,
    this stop costs me equity_loss% of my whole account" - just
    price_loss_pct scaled by the allocation, no actual share count or
    account dollar value needed.
    """
    if entry_price is None or stop_price is None or entry_price <= 0:
        return None
    price_loss_pct = abs(entry_price - stop_price) / entry_price * 100
    return {
        "price_loss_pct": price_loss_pct,
        "equity_loss_pcts": {
            allocation: price_loss_pct * allocation / 100
            for allocation in PLAN_ALLOCATION_PCTS
        },
    }


def fetch_latest_price(symbol):
    """
    Returns the most recent closing price for a symbol (a plain, current
    "what's it worth right now" lookup - not a full history fetch), or
    None if Yahoo Finance has no recent data for it. Used anywhere that
    just needs today's price: the Shortlist page's unrealized P/L, and
    the Open Positions page's equity/heat calculations.

    Also returns None if the lookup itself blows up (a network hiccup,
    Yahoo rate-limiting, etc.) - every caller already handles None as
    "no price available right now," which beats crashing a whole page
    over one symbol's failed lookup. One retry on a rate limit (same
    reasoning as warm_price_cache_for_symbol() above - it often clears
    within a couple seconds) before giving up, since with no retry at
    all a single passing rate-limit blip on one symbol showed up as a
    permanent-looking "no current price available" for that symbol
    until the minute-long cache below expired.

    Cached for just a minute, not the hour fetch_history() uses - this
    IS the still-moving "right now" price, so it needs to stay fresh.
    Even a minute is enough to stop the Journal Session's Skip/Save &
    Next from re-fetching a position's current price on every unrelated
    rerun while you're still looking at the same ticker.
    """
    for attempt in range(2):
        try:
            recent = yf.Ticker(symbol).history(period="5d")
        except YFRateLimitError:
            if attempt == 0:
                time.sleep(2)
                continue
            return None
        except Exception:
            return None
        if recent.empty:
            return None
        # A REAL BUG lived here: Yahoo sometimes reports today's row with
        # Volume filled in but Close still NaN (today's session not fully
        # finalized in their feed yet) - the exact same gotcha warm_price_
        # cache_for_symbol() already guards against for the persistent
        # cache, but this raw "right now" lookup never checked for it.
        # `recent.empty` is False in that case (the row exists), so this
        # returned a bare NaN float instead of None - which every caller's
        # `if current_price is None` check does NOT catch (NaN is not
        # None), silently poisoning any sum it fed into (get_calculated_
        # account_value()'s unrealized P/L, and every dashboard tile built
        # from it, all showing "$nan"). Falling back to the most recent
        # row that DOES have a real close (usually just yesterday's) keeps
        # this useful instead of blanking out every open position's price
        # during Yahoo's every-so-often data lag.
        valid_closes = recent["Close"].dropna()
        return None if valid_closes.empty else valid_closes.iloc[-1]


@st.cache_data(ttl=86400, show_spinner=False)
def fetch_earnings_dates_in_range(symbol, start_date, end_date):
    """
    Every earnings-release date for `symbol` (past or future) that falls
    within [start_date, end_date] (plain dates, inclusive) - used by
    build_figure()'s earnings marker (see its own docstring), not the
    "within 10 days" badge (that's warm_earnings_cache_for_symbol()'s
    persistent next_earnings_date, a completely different, forward-only
    lookup). yfinance has no native "give me dates between X and Y"
    query, only a `limit` on how many of the most-recent-around-now
    records to return - 20 (versus warm_earnings_cache_for_symbol()'s
    12, which only ever needs the next upcoming one) gives roughly 5
    years of quarterly-earnings headroom either direction, plenty for
    any trade this app would realistically be reviewing.

    Returns [] on any failure (bad symbol, rate-limited, no data) - same
    "a chart never crashes over one lookup" convention as
    fetch_latest_price() above. Cached a full day, not the hour
    fetch_history() uses - earnings dates don't change intraday.
    """
    try:
        earnings = yf.Ticker(symbol).get_earnings_dates(limit=20)
    except Exception:
        return []
    if earnings is None or earnings.empty:
        return []
    index = earnings.index.tz_localize(None) if earnings.index.tz is not None else earnings.index
    return sorted(d.date() for d in index if start_date <= d.date() <= end_date)


def get_calculated_account_value(conn, account=None):
    """
    Today's account value, built up from the Jan 1 baseline (database.
    get_account_value()) plus everything that's happened since:
    deposits, closed-trade P/L, and every open position's unrealized
    P/L right now - rather than needing the real number typed in and
    kept up to date by hand. Returns None if no Jan 1 baseline has been
    set yet (database.set_account_value()). `account` (None = all
    accounts combined, database.UNASSIGNED, or one account number)
    limits every part of the calculation to that account.

    Extracted from what used to be dashboard.py's own inline
    calculation (its Account Performance section).
    Always anchored at Jan 1 specifically - not a general "value as of
    any date" function, since unrealized P/L only means anything for
    RIGHT NOW (a past date's open positions would need historical
    prices this app doesn't track - see project notes on why a true
    historical account-value curve isn't built yet).
    """
    jan1_balance = database.get_account_value(conn, account)
    if not jan1_balance:
        return None

    jan1_date = date(timeutil.today_eastern().year, 1, 1)
    deposits = database.get_deposits(conn, account)
    deposits_this_year = sum(d["amount"] for d in deposits if d["deposit_date"] >= jan1_date)
    realized_pl_this_year = database.get_realized_pl_since(conn, jan1_date, account)

    total_unrealized_pl_now = 0.0
    for position in database.get_open_positions(conn, account):
        current_price = fetch_latest_price(position["symbol"])
        if current_price is None:
            continue
        total_unrealized_pl_now += open_position_returns(position, current_price)["unrealized_pl"]

    return jan1_balance + deposits_this_year + realized_pl_this_year + total_unrealized_pl_now


def open_position_returns(position, current_price, account_value=None):
    """
    unrealized_pl, pct_change (of cost basis), and pct_of_account (of
    total account value) for one open position - the shared math behind
    the Journal Session's live fact tiles (pages/2_Shortlist.py's
    render_position_stats()), the Daily Report's per-position line
    (daily_report.py), and get_calculated_account_value() above, so all
    three can never drift apart.

    `current_price` is passed in rather than fetched here - callers
    already have their own reasons for how/when they fetch it (a
    spinner, a specific retry policy). `account_value` is optional -
    pct_of_account comes back None without it, same as "no Jan 1
    baseline set yet" elsewhere in this app.
    """
    is_short = position["direction"] == "SHORT"
    if is_short:
        unrealized_pl = (position["avg_price"] - current_price) * position["quantity"]
    else:
        unrealized_pl = (current_price - position["avg_price"]) * position["quantity"]
    pct_change = unrealized_pl / (position["avg_price"] * position["quantity"]) * 100
    pct_of_account = (current_price * position["quantity"]) / account_value * 100 if account_value else None
    return {"unrealized_pl": unrealized_pl, "pct_change": pct_change, "pct_of_account": pct_of_account}


def build_mark_to_market_curve(trades_records, open_positions, daily_index):
    """
    Builds a day-by-day account P/L series across every day in
    `daily_index` - a real, mark-to-market equity curve, not just "credit
    the whole gain to the day a position was sold." A CLOSED trade
    contributes its actual day-by-day paper gain/loss (from real daily
    closing prices - see fetch_daily_closes() below) for every day it
    was open, then its real realized profit_loss (not a price estimate)
    from its exit day onward. A currently OPEN position contributes that
    same day-by-day paper gain/loss all the way through to today.

    Without this, a position held for two months but sold in one big win
    showed up as a single vertical jump on the day it was sold - real,
    accurate P/L, but visually misleading, since none of the gain was
    actually "made" that one day; it built up gradually while the
    position was open. This spreads it back out across the days it
    actually happened.

    `trades_records`/`open_positions` are plain dict records (from
    DataFrame.to_dict("records") / database.get_open_positions()) rather
    than DataFrames, since this loops row by row anyway.

    Fetches each symbol's price history ONCE (the widest window any of
    its trades/positions need), not once per trade - a symbol traded
    many times used to mean that many separate calls to fetch_daily_
    closes(), each with a different exact (symbol, start, end) cache
    key, so its st.cache_data caching almost never actually hit for a
    repeatedly-traded symbol. Slicing each trade's own [entry, exit]
    window out of the one wider fetch afterward gives numerically
    identical results (the wider fetch's forward-fill can only ever have
    MORE valid data behind any given day, never less), just far fewer
    live Yahoo Finance calls.

    Shared by the Dashboard's Equity Curve chart and its Account
    Performance tiles - moved here from dashboard.py so both read the
    account's performance the exact same way.
    """
    # .normalize() (here and at every other pd.Timestamp(...) conversion
    # in this function) drops entry_date/date down to midnight before
    # using it as a lookup key against daily_index/symbol_closes, which
    # are always midnight-stamped, one entry per calendar day. Without
    # it, a SnapTrade-sourced trade's now-real execution time (see
    # database.get_trades()) would shift every day-level slice/lookup
    # below by however many hours past midnight the trade happened -
    # e.g. losing an entire day's contribution off either end of a
    # .loc[entry:exit_] slice, or writing the real booked profit_loss
    # onto a timestamp that doesn't exist in the index instead of
    # actually overwriting the exit day's estimate (see below).
    symbol_windows = {}
    for trade in trades_records:
        entry, exit_ = pd.Timestamp(trade["entry_date"]).normalize(), pd.Timestamp(trade["date"]).normalize()
        lo, hi = symbol_windows.get(trade["symbol"], (entry, exit_))
        symbol_windows[trade["symbol"]] = (min(lo, entry), max(hi, exit_))
    for position in open_positions:
        entry = pd.Timestamp(position["entry_date"]).normalize()
        lo, hi = symbol_windows.get(position["symbol"], (entry, daily_index.max()))
        symbol_windows[position["symbol"]] = (min(lo, entry), max(hi, daily_index.max()))

    symbol_closes = {
        symbol: fetch_daily_closes(symbol, window_start, window_end)
        for symbol, (window_start, window_end) in symbol_windows.items()
    }

    total = pd.Series(0.0, index=daily_index)

    for trade in trades_records:
        entry = pd.Timestamp(trade["entry_date"]).normalize()
        exit_ = pd.Timestamp(trade["date"]).normalize()
        is_short = trade["direction"] == "SHORT"
        entry_price = trade["sell_price"] if is_short else trade["buy_price"]

        closes = symbol_closes[trade["symbol"]].loc[entry:exit_]
        if closes.empty:
            # No price history for this stretch - fall back to crediting
            # the whole gain on the exit day rather than losing it entirely.
            contribution = pd.Series(0.0, index=daily_index)
            contribution.loc[contribution.index >= exit_] = trade["profit_loss"]
            total += contribution
            continue

        # Converts the real, un-adjusted price/quantity from the actual
        # trade into the SAME "today's share count" terms fetch_daily_
        # closes() already returns - see split_adjustment_factor()'s own
        # docstring for why comparing them directly (without this) can
        # show a fake, enormous one-day "gain" for a stock that later
        # did a split (SQQQ's reverse splits are what surfaced this).
        factor = split_adjustment_factor(trade["symbol"], entry)
        adjusted_entry_price = entry_price / factor
        adjusted_quantity = trade["quantity"] * factor

        paper_pl = (closes - adjusted_entry_price) * adjusted_quantity * (-1 if is_short else 1)
        # The exit day's own estimate (from that day's closing price) is
        # replaced with the REAL booked profit_loss - a real fill price
        # during the day can differ slightly from that day's close, and
        # this is the one number we actually know for certain. Reindexing
        # onto the full daily_index and forward-filling then carries that
        # real number forward through every day after (today included).
        paper_pl.loc[exit_] = trade["profit_loss"]
        contribution = paper_pl.reindex(daily_index).ffill().fillna(0)
        total += contribution

    for position in open_positions:
        entry = pd.Timestamp(position["entry_date"]).normalize()
        is_short = position["direction"] == "SHORT"

        closes = symbol_closes[position["symbol"]].loc[entry:daily_index.max()]
        if closes.empty:
            continue

        factor = split_adjustment_factor(position["symbol"], entry)
        adjusted_entry_price = position["avg_price"] / factor
        adjusted_quantity = position["quantity"] * factor

        paper_pl = (closes - adjusted_entry_price) * adjusted_quantity * (-1 if is_short else 1)
        total += paper_pl.reindex(daily_index).ffill().fillna(0)

    return total


def period_pl_from_curve(curve, window_start):
    """
    Real $ P/L from `window_start` through `curve`'s last point -
    curve.iloc[-1] minus its value as of window_start, correctly
    excluding whatever had already accrued before the window started
    (as opposed to a closed trade's full profit_loss, or an open
    position's full since-entry unrealized P/L, which don't distinguish
    "gained before this window" from "gained during it").

    `window_start=None` (or a date earlier than the curve itself starts)
    means "from the very beginning" - the curve's own first value.

    Shared by the Dashboard's Account Performance tiles and its Equity
    Curve chart, so both read a given
    window's gain exactly the same way and can never disagree about it
    - a real bug this fixes: Account Performance used to compute YTD
    with a different formula than the Equity Curve chart's own YTD line
    (crediting a trade's entire profit_loss/a position's entire
    unrealized P/L rather than just the portion earned since the
    window started), so the two could show different numbers for
    "YTD" any time a trade or open position spanned the window
    boundary - not fixable by making them share the same underlying
    curve alone, only by making them share this same math too.
    """
    effective_start = curve.index.min() if window_start is None else max(window_start, curve.index.min())
    baseline = curve.asof(effective_start)
    if baseline is None or pd.isna(baseline):
        baseline = 0.0
    return curve.iloc[-1] - baseline


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_daily_closes(symbol, start, end):
    """
    Returns a daily closing-price Series for `symbol` from `start` to `end`
    (inclusive), reindexed onto every single calendar day and forward-filled
    - so a weekend or holiday carries the prior trading day's close instead
    of leaving a gap. Used to mark a position to market day-by-day for the
    Dashboard's equity curve (see build_mark_to_market_curve() there),
    rather than crediting a trade's entire gain to the single day it was
    sold. Empty Series if Yahoo Finance has no data for this symbol/range.

    Cached for an hour: the Dashboard's equity curve window selector
    (1M/3M/6M/etc.) reruns this whole page on every click, and price
    history for any day that's already passed never changes - only
    today's still-moving price does, so an hour-old cache is a fine
    tradeoff against re-fetching the same symbol's history from Yahoo
    Finance on every single widget interaction.
    """
    try:
        history = yf.Ticker(symbol).history(start=start, end=end + timedelta(days=1))
    except Exception:
        return pd.Series(dtype=float)
    if history.empty:
        return pd.Series(dtype=float)
    history.index = history.index.tz_localize(None)
    daily_index = pd.date_range(start=start, end=end, freq="D")
    return history["Close"].reindex(daily_index).ffill()


@st.cache_data(ttl=86400, show_spinner=False)
def _symbol_splits(symbol):
    """
    All-time split history for `symbol`, straight from yfinance -
    split out from split_adjustment_factor() below so the actual
    Yahoo Finance call happens once per SYMBOL and is cached that way,
    not once per (symbol, since) pair. yf.Ticker(...).splits already
    returns a symbol's entire split history regardless of any date
    filter, so calling it fresh for every distinct `since` a caller
    passed (e.g. once per trade in dashboard.py's equity curve, one
    call per differing entry date) was repeating the identical fetch.
    """
    try:
        return yf.Ticker(symbol).splits
    except Exception:
        return pd.Series(dtype=float)


def split_adjustment_factor(symbol, since):
    """
    Returns the cumulative stock-split ratio for every split `symbol` has
    had strictly after `since`, up through today - 1.0 if there weren't
    any, so callers can always multiply by this unconditionally.

    Needed because yf.Ticker(...).history() always returns prices
    restated in TODAY's post-split share terms (Yahoo rewrites its whole
    price history so a chart never shows a fake jump right on the split
    date) - a real trade price recorded on `since` reflects the share
    count that existed THEN, not today's. SQQQ (a leveraged ETF prone to
    periodic reverse splits from value decay) is what surfaced this: a
    trade from before one of its reverse splits showed an almost
    100,000% one-day "gain" in the equity curve, purely from comparing a
    real, un-adjusted historical entry price against yfinance's already
    split-adjusted daily closes - not a real price move at all. Dividing
    a stored entry price by this factor (and multiplying quantity by it)
    converts it into the same today's-share-terms convention
    fetch_daily_closes() already returns, before the two get compared.

    The underlying fetch (_symbol_splits() above) is cached for a day
    (splits are rare, announced well in advance, and won't change
    mid-session) - the `since`-based filtering itself is cheap enough
    (a plain in-memory filter over one symbol's small split list) not
    to need its own cache.
    """
    splits = _symbol_splits(symbol)
    if splits.empty:
        return 1.0
    since_ts = pd.Timestamp(since)
    if since_ts.tzinfo is None and splits.index.tz is not None:
        since_ts = since_ts.tz_localize(splits.index.tz)
    later_splits = splits[splits.index > since_ts]
    return float(later_splits.prod()) if not later_splits.empty else 1.0


def add_gradient_background(fig, height, top_margin, bottom_margin):
    """
    Gives a figure the soft top-to-bottom background gradient (see
    GRADIENT_STOPS). Plotly's background colors can only be one flat
    color, so this makes the chart itself see-through and puts a
    gradient PICTURE behind it instead.

    The picture is a tiny SVG (a vector image described in text) that
    gets stretched into place. Plotly positions images relative to the
    PLOT AREA (the part inside the margins) and cuts a picture off at
    the plot area's TOP edge (measured by rendering one) - so the
    picture starts exactly at the top of the plot area and runs down past
    the bottom margin, and the TOP margin is simply painted with the
    gradient's first color (GRADIENT_STOPS[0]) so it blends in with
    where the picture begins. Horizontally the picture is made much
    wider than needed (a vertical gradient looks the same at any width),
    so it also covers the side margins without us knowing the width.
    """
    stops = "".join(
        f'<stop offset="{offset}" stop-color="{color}"/>' for offset, color in GRADIENT_STOPS)
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="100" '
        'viewBox="0 0 10 100" preserveAspectRatio="none">'
        f'<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">{stops}</linearGradient></defs>'
        '<rect width="10" height="100" fill="url(#g)"/></svg>'
    )
    source = "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()
    plot_height = height - top_margin - bottom_margin
    fig.update_layout(
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor=GRADIENT_STOPS[0][1],
        images=[dict(
            source=source, xref="paper", yref="paper",
            x=-1, y=1, sizex=3, sizey=(plot_height + bottom_margin) / plot_height,
            xanchor="left", yanchor="top", sizing="stretch", layer="below",
        )],
    )


def style_simple_chart(fig, value_axis_title, height=350, horizontal=False):
    """
    Applies this app's shared dark look to a plain bar/line figure -
    the Dashboard's summary charts and the Open Positions charts all
    use this (the full price charts have their own styling inside
    build_figure()). Returns the same figure, styled, so it can be
    passed straight into st.plotly_chart(). Until this existed, the
    exact same styling block was copy-pasted around both pages.

    Set horizontal=True for a horizontal bar chart (orientation="h" on
    the trace itself) - the dollar/value axis is x instead of y there,
    so value_axis_title labels the x axis instead of the y axis.
    """
    fig.update_layout(
        height=height,
        margin=dict(t=10, b=45),
        font=dict(color=CHART_TEXT_COLOR),
    )
    add_gradient_background(fig, height, top_margin=10, bottom_margin=45)
    if horizontal:
        fig.update_layout(xaxis_title=value_axis_title)
        # A bar's "outside" text label sits just past its own end - for
        # whichever bar is closest to the axis max, that label has no
        # room left and gets clipped at the plot's edge. Padding the
        # range a bit past the largest value leaves room for it.
        values = [v for trace in fig.data for v in (trace.x or []) if v is not None]
        if values:
            fig.update_xaxes(range=[min(0, min(values)), max(values) * 1.2])
    else:
        fig.update_layout(yaxis_title=value_axis_title)
    fig.update_xaxes(gridcolor=GRIDLINE_COLOR, showgrid=True, zeroline=False)
    fig.update_yaxes(gridcolor=GRIDLINE_COLOR, showgrid=True, zeroline=False)
    return fig


def render_png(fig, width=1200, scale=1.5):
    """
    Renders a Plotly figure to PNG bytes via kaleido. Tries the plain,
    ordinary render first - on a machine that already has a working
    Chrome install (kaleido finds it automatically), that's all this
    ever does.

    Only if that fails does this fall back to explicitly pointing
    kaleido at a system-installed Chromium - installed via apt, either
    from packages.txt (Streamlit Community Cloud) or a dedicated step
    in the GitHub Actions workflow (nightly_archive.py's run), both of
    which let apt handle Chromium's own system-library dependencies
    correctly. This deliberately avoids letting kaleido download its
    own standalone copy, which turned out to be actively harmful during
    development: once downloaded, kaleido preferred that copy over an
    already-working system browser, and the downloaded build failed to
    even launch, on both Windows (a missing runtime dependency) and a
    Linux server (missing shared libraries a minimal container doesn't
    have) - two different failures with the same root cause.

    `width` and `scale` are passed straight to kaleido: without them,
    Plotly falls back to a bare 700px-wide render, which looks blurry
    once Streamlit stretches it to fill a much wider page. Physical
    pixel width is width*scale (1800px here) - enough to stay sharp at
    typical page widths without the excess of the original 1400/2
    (2800px) combo, which was costing real Neon storage: every archived
    Logbook chart is a permanent BYTEA row that never goes away on its
    own, and at 641 charts already sitting at ~256KB average, image
    size directly drives how much runway the database's storage limit
    has left. This combo renders visually indistinguishable from the
    old one at normal viewing sizes while cutting file size by roughly
    a third - confirmed by comparing real renders side by side, not
    just resolution math.
    """
    try:
        return fig.to_image(format="png", width=width, scale=scale)
    except Exception:
        import shutil
        import kaleido

        chromium_path = shutil.which("chromium") or shutil.which("chromium-browser")
        if not chromium_path:
            raise

        fig_dict = fig.to_dict()
        return kaleido.calc_fig_sync(
            fig_dict, opts={"format": "png", "width": width, "scale": scale},
            kopts={"path": chromium_path})


def build_archive_snapshot(symbol, entry_date, buy_price, entry_label, as_of, direction="LONG", stop_loss=None):
    """
    Builds the fixed-format chart image archived into a ticker's Logbook:
    always the most recent ARCHIVE_VISIBLE_TRADING_DAYS ending at `as_of`,
    in the same dark DeepVue style no matter when it's generated (a
    Save-button click during the day, or the nightly fallback job), so
    entries are visually comparable day to day rather than reflecting
    whatever the interactive chart happened to be showing. A bit of
    blank space is added after today's candle (ARCHIVE_RIGHT_MARGIN_
    FRACTION) so it sits around 3/4 of the way across instead of jammed
    against the right edge. The one thing NOT frozen to a default is
    moving averages - those come from your saved Chart Settings
    (database.get_chart_preferences()), the same ones the interactive
    chart shows, so an archived snapshot never falls out of sync with
    what you've actually configured. `direction` ("LONG" or "SHORT")
    decides which way the entry marker points - see build_figure().
    `stop_loss`, if given, draws the same thin grey stop line the
    interactive chart shows. Also includes this symbol's saved
    drawings (see database.get_drawings()), the same as the
    interactive chart. Returns PNG bytes, or None if no price data was
    found, OR if the most recent trading day's candle isn't actually in
    the fetched data yet - see the completeness check right after the
    fetch below.
    """
    conn = database.get_connection()
    saved_prefs = database.get_chart_preferences(conn)
    drawings = database.get_drawings(conn, symbol)
    ma_periods = parse_ma_periods(saved_prefs["ma_text"])
    ma_colors = {
        period: saved_prefs["ma_colors"].get(str(period), MA_PALETTE[i % len(MA_PALETTE)])
        for i, period in enumerate(ma_periods)
    }
    settings = {
        **DEFAULT_SETTINGS, "ma_periods": ma_periods, "ma_colors": ma_colors,
        "ma_type": saved_prefs["ma_type"],
    }

    visible_days = ARCHIVE_VISIBLE_TRADING_DAYS * LOOKBACK_DAYS_PER_PERIOD["1d"]
    display_start = as_of - timedelta(days=visible_days)
    display_end = as_of + timedelta(days=1)

    max_ma_period = max(settings["ma_periods"], default=0)
    lookback_days = max_ma_period * LOOKBACK_DAYS_PER_PERIOD["1d"]
    fetch_start = display_start - timedelta(days=lookback_days)

    history = fetch_history(
        symbol, fetch_start, display_start, display_end, "1d", settings["ma_periods"], settings["ma_type"])
    if history.empty:
        return None

    # A real production bug: Yahoo Finance sometimes hasn't published a
    # trading day's finalized daily candle yet at the moment this runs
    # (right after close, or a holiday/weekend with no new candle at
    # all) - fetch_history() then silently returns data that only
    # reaches through the PREVIOUS trading day, with no error of any
    # kind. Without this check, that got baked into the Logbook as if
    # it were a complete "as of today" chart, permanently missing
    # today's candle - confirmed for real against a SNOW journal entry
    # whose archived chart was actually one day stale. Refusing here
    # (same as the "no data at all" case above) means the caller's
    # existing "couldn't build a chart" handling kicks in instead - for
    # the live Tweet flow, a clear message and no chart image; for the
    # nightly job, the entry is simply retried on its next run once
    # the real data is ready.
    #
    # Only enforced when as_of's own day is ALREADY supposed to have a
    # finished close (as_of.date() <= expected_last_trading_day()) -
    # another real production bug this same check used to cause: the
    # Shortlist page's Save button and Journal Session both archive
    # using as_of=today's literal date, even for a pre-market or
    # intraday session run before today's close, not just an evening
    # one. Demanding today's FINAL candle in that case asks for
    # something that, by definition, doesn't exist yet - every same-day
    # archive attempted before the close came back None (silently
    # missing chart, then a Daily Report with none of today's charts in
    # it) for that reason alone, nothing to do with the Yahoo
    # publish-lag this check actually exists to catch. When as_of is
    # still-open today, this accepts whatever's most recently available
    # instead - today's own still-forming candle if the market's open,
    # or yesterday's if it's pre-market - the same live view the
    # interactive chart already shows during the day.
    if as_of.date() <= timeutil.expected_last_trading_day() and history.index[-1].date() != as_of.date():
        return None

    entry_point = {"entry_date": entry_date, "buy_price": buy_price, "direction": direction} if buy_price is not None \
        else {"entry_date": entry_date, "buy_price": price_near_date(history, entry_date), "direction": direction}

    margin_days = visible_days * ARCHIVE_RIGHT_MARGIN_FRACTION
    visible_range = (display_start, display_end + timedelta(days=margin_days))

    fig, _fit_payload = build_figure(
        symbol, history, entry_point, settings, entry_label=entry_label, visible_range=visible_range,
        stop_loss=stop_loss, drawings=drawings, include_summary_header=True)
    return render_png(fig)


def build_trade_review_snapshot(
    symbol, entry_date, exit_date, buy_price, sell_price, direction, timeframe_label, settings,
    view_range_override=None, exits=None,
):
    """
    Builds a chart snapshot for the Trade Review Session (see
    pages/1_Trade_Analyzer.py), at whichever timeframe was on screen
    when "Save this timeframe" was clicked - a DIFFERENT shape from
    build_archive_snapshot() above, which is anchored to "today" and
    fixed to Daily for the nightly Logbook archive. This one is
    anchored to the TRADE's own entry/exit dates instead, at a
    caller-chosen timeframe (30 Min/Hourly/Daily/Weekly/Monthly - see
    TIMEFRAMES), since a review is about what happened around that
    specific trade, not a rolling window ending today. The visible-range/
    fetch-window math mirrors pages/1_Trade_Analyzer.py's own
    interactive chart exactly, just extracted so it can run once per
    timeframe instead of once per page load.

    `settings` is whatever the review session's Timeframe/Chart Settings
    controls currently show (MA periods/type, price scale) - the
    snapshot captures what's actually on screen, not a separately-saved
    preference set. Unlike build_archive_snapshot(), this doesn't
    include an overlay ticker - a review snapshot is about this trade's
    own price action, and keeping this simple avoids a second live fetch
    per snapshot. Saved drawings for the symbol ARE included, same as
    every other chart in this app. Returns PNG bytes, or None if no
    price data was found for this timeframe/window.

    `view_range_override`, if given, is a (visible_start, visible_end)
    pair of real datetimes - whatever the interactive chart's OWN
    x-axis range currently is (see render_interactive_chart()'s
    "view_range" in its returned dict) - used INSTEAD of the usual
    entry/exit-date-derived default below. This is what lets "Save this
    timeframe" (pages/1_Trade_Analyzer.py's Review Session) capture
    wherever you've actually panned/zoomed to, rather than always
    resetting to the default view.

    `exits`, if given, is a list of {"date", "price", "quantity"} dicts -
    every individual sell event for a buy lot reviewed together as one
    combined step (see pages/1_Trade_Analyzer.py's
    _group_trades_into_lots()/_combine_trade_group()). `exit_date`/
    `sell_price` above still drive the default visible window (the
    LATEST exit, same as always), but when `exits` has more than one
    entry, build_figure() draws one marker per actual exit instead of a
    single marker at the blended average - see its own docstring.
    """
    conn = database.get_connection()
    drawings = database.get_drawings(conn, symbol)

    interval, padding_days = TIMEFRAMES[timeframe_label]
    max_ma_period = max(settings["ma_periods"], default=0)
    lookback_days = max_ma_period * LOOKBACK_DAYS_PER_PERIOD[interval]

    if view_range_override is not None:
        visible_start, visible_end = view_range_override
        # No FETCH_BUFFER_MULTIPLIER-wide fetch needed here - that
        # buffer exists to support panning/zooming a FRESH default view
        # on the interactive chart; this is reproducing an already-
        # chosen view for a static image, so only real moving-average
        # warm-up before visible_start is needed, nothing wider.
        fetch_start = visible_start - timedelta(days=lookback_days)
    else:
        visible_start = entry_date - timedelta(days=padding_days)
        # + right_margin_timedelta() so the last real candle doesn't sit
        # jammed against the right edge of the chart - see its own docstring.
        visible_end = exit_date + timedelta(days=padding_days) + right_margin_timedelta(interval)

        # Fetched (not necessarily DISPLAYED - see below) starting this
        # much further back, so the longest selected moving average
        # already has a full real warm-up window by the time
        # visible_start begins, instead of only "warming up" partway
        # through the visible chart.
        fetch_padding_days = padding_days * FETCH_BUFFER_MULTIPLIER
        wide_start = entry_date - timedelta(days=fetch_padding_days)
        fetch_start = wide_start - timedelta(days=lookback_days)

    # Trimmed to just outside the visible window here (a 1-day margin,
    # not all the way out to wide_start/FETCH_BUFFER_MULTIPLIER) - this
    # is a STATIC snapshot, never scrolled/panned like the interactive
    # chart, so it doesn't need the wider buffer that exists for that.
    # Keeping it anyway was a real bug: a candlestick trace holding much
    # more data than the figure's xaxis "range" actually shows, combined
    # with the rangebreaks that hide weekends/overnight hours, confused
    # Plotly/Kaleido's static rendering into leaving a large blank gap
    # (moving-average lines visible, candlesticks missing) on the left
    # side of the image - confirmed by comparing a wide-trimmed render
    # against this same tightly-trimmed one.
    history = fetch_history(
        symbol, fetch_start, visible_start - timedelta(days=1), visible_end + timedelta(days=1),
        interval, settings["ma_periods"], settings["ma_type"])
    if history.empty:
        return None

    entry_point = {
        "entry_date": entry_date, "buy_price": buy_price,
        "exit_date": exit_date, "sell_price": sell_price, "direction": direction,
    }
    if exits:
        entry_point["exits"] = exits
    entry_label = "Short Entry" if direction == "SHORT" else "Entry"

    fig, _fit_payload = build_figure(
        symbol, history, entry_point, settings, entry_label=entry_label, interval=interval,
        visible_range=(visible_start, visible_end), drawings=drawings, show_earnings_markers=True,
        include_summary_header=True)
    return render_png(fig)


def build_ticker_overview_snapshot(symbol, fills, timeframe_label, settings, view_range_override=None):
    """
    A static PNG of a ticker's OVERVIEW chart (every buy/sell as an
    arrow - see build_figure()'s `fills`), for tweeting it from the
    Review Session. Mirrors build_trade_review_snapshot() above:
    `view_range_override`, if given, is whatever (start, end) the
    interactive chart is currently panned/zoomed to, so the image
    matches what's on screen; otherwise the window spans the first to
    the last fill with a little padding. Like the interactive overview,
    it shows no saved drawings. Returns PNG bytes, or None if there's no
    price data.
    """
    interval, padding_days = TIMEFRAMES[timeframe_label]
    padding_days = max(1, padding_days // 4)  # same tighter window the interactive overview uses
    lookback_days = max(settings["ma_periods"], default=0) * LOOKBACK_DAYS_PER_PERIOD[interval]

    if view_range_override is not None:
        visible_start, visible_end = view_range_override
    else:
        visible_start = min(f["date"] for f in fills) - timedelta(days=padding_days)
        visible_end = max(f["date"] for f in fills) + timedelta(days=padding_days) + right_margin_timedelta(interval)
    fetch_start = visible_start - timedelta(days=lookback_days)

    history = fetch_history(
        symbol, fetch_start, visible_start - timedelta(days=1), visible_end + timedelta(days=1),
        interval, settings["ma_periods"], settings["ma_type"])
    if history.empty:
        return None

    first_fill = min(fills, key=lambda f: f["date"])
    fig, _fit_payload = build_figure(
        symbol, history, {"entry_date": first_fill["date"], "buy_price": first_fill["price"]}, settings,
        entry_label="Added", interval=interval, visible_range=(visible_start, visible_end), drawings=[],
        show_earnings_markers=True, include_summary_header=True, fills=fills)

    # A still image has no zoom handler to resize the price lines (the
    # interactive chart does it in chart_component/index.html), so work
    # out the line length here from how wide a bar is in this image:
    # the plot area is about 1200 - 10 - 60 pixels wide (render_png()'s
    # width minus build_figure()'s side margins).
    visible_bars = max(1, int(((history.index >= pd.Timestamp(visible_start)) & (history.index <= pd.Timestamp(visible_end))).sum()))
    spacing_px = (1200 - 10 - 60) / visible_bars
    line_length = (spacing_px * CANDLE_WIDTH_FRACTION + 2 * FILL_LINE_MARGIN_PX) * FILL_LINE_LENGTH_SCALE
    for trace in fig.data:
        if trace.meta == "fill_line":
            trace.marker.size = line_length
    return render_png(fig)


def color_input(container, label, default_color, key):
    """
    A hex-code text box with a small color-swatch preview underneath,
    used everywhere in this toolbar instead of st.color_picker.
    st.color_picker's own picker panel (the gradient square/hue slider)
    renders as a floating overlay Streamlit doesn't count as "inside"
    whatever container it's nested in - so inside this toolbar's Chart
    Settings expander, clicking that panel closed the whole expander
    before the picked color ever took effect (a Streamlit platform
    quirk, not something fixable from here). A plain text box has no
    floating panel of its own, so it can't run into that.

    Not module-private (no longer has a leading underscore) - the
    Settings page reuses this same widget for the app's chart accent
    color (see get_accent_color()/_component_theme_colors() below)
    rather than building a second color-input pattern from scratch.
    """
    color = container.text_input(label, value=default_color, key=key, max_chars=7)
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        color = default_color
    container.markdown(
        f'<div style="width:100%;height:0.6rem;border-radius:3px;'
        f'background:{color};margin-top:-0.6rem;"></div>',
        unsafe_allow_html=True,
    )
    return color


def render_settings_toolbar(container, key_prefix):
    """
    Renders the "Chart Settings" panel (chart type, colors, price scale,
    moving averages, overlay ticker) and returns a settings dict shaped
    like DEFAULT_SETTINGS above. Used by any page that wants the same
    interactive Chart Settings experience Trade Analyzer introduced.

    This is an expander, not a popover - a popover auto-closes on any
    click it considers "outside" itself, which caused the same kind of
    problem color_input() below is guarding against (see its docstring).
    An expander only closes when you click its own header again.

    `key_prefix` must be unique to the caller (e.g. "position", "watchlist",
    "trade_analyzer") - Shortlist's Open Positions and Watchlist sections
    each render their own copy of this toolbar on the same page, and
    every widget needs a distinct key or Streamlit raises a
    StreamlitDuplicateElementId error.

    Moving averages are the one setting that's saved permanently (see
    database.get_chart_preferences()/save_chart_preferences()) - typing
    in a new set of periods, changing a color, or switching SMA/EMA
    saves it right away, so it's still there next time the app is
    opened, on any device, until it's changed again. Everything else
    here (chart type, candle colors, price scale, overlay ticker) stays
    session-only, as before.
    """
    conn = database.get_connection()
    saved_prefs = database.get_chart_preferences(conn)

    with container.expander("Chart Settings"):
        chart_type = st.radio(
            "Chart Type", ["Candlestick", "Line"], horizontal=True, key=f"{key_prefix}_chart_type")
        price_scale = st.radio(
            "Price Scale", ["Linear", "Log"], horizontal=True, key=f"{key_prefix}_price_scale")

        if chart_type == "Candlestick":
            candle_cols = st.columns(2)
            up_color = color_input(candle_cols[0], "Bullish candle", UP_CANDLE_COLOR, f"{key_prefix}_up_color_v2")
            down_color = color_input(candle_cols[1], "Bearish candle", DOWN_CANDLE_COLOR, f"{key_prefix}_down_color_v2")
            line_color = None
        else:
            up_color = down_color = None
            line_color = color_input(st, "Line color", CATEGORICAL_PALETTE[0], f"{key_prefix}_line_color")

        ma_text = st.text_input(
            "Moving Averages (comma-separated periods)", value=saved_prefs["ma_text"],
            placeholder="e.g. 9, 21, 50", key=f"{key_prefix}_ma_text_input",
        )
        ma_periods = parse_ma_periods(ma_text)

        ma_type = st.radio(
            "Moving Average Type", ["SMA", "EMA"],
            index=["SMA", "EMA"].index(saved_prefs["ma_type"]),
            horizontal=True, key=f"{key_prefix}_ma_type",
        )

        ma_colors = {}
        if ma_periods:
            ma_color_cols = st.columns(len(ma_periods))
            for i, period in enumerate(ma_periods):
                default_color = saved_prefs["ma_colors"].get(
                    str(period), MA_PALETTE[i % len(MA_PALETTE)])
                ma_colors[period] = color_input(
                    ma_color_cols[i], f"{period}-period", default_color, f"{key_prefix}_ma_color_{period}")

        current_colors = {str(period): color for period, color in ma_colors.items()}
        if (ma_text != saved_prefs["ma_text"] or current_colors != saved_prefs["ma_colors"]
                or ma_type != saved_prefs["ma_type"]):
            database.save_chart_preferences(conn, ma_text, ma_colors, ma_type)

        overlay_symbol = st.text_input(
            "Overlay Ticker (optional)", value="", placeholder="e.g. SPY, QQQ",
            key=f"{key_prefix}_overlay_symbol",
        ).strip().upper()
        overlay_color = None
        if overlay_symbol:
            overlay_color = color_input(st, "Overlay color", CATEGORICAL_PALETTE[4], f"{key_prefix}_overlay_color")
            st.caption(
                "The overlay ticker gets its own price scale on the left "
                "(the dashed line) - comparing two different stocks' dollar "
                "prices on the SAME scale wouldn't mean anything, since "
                "they're not likely to trade anywhere near each other."
            )

    return {
        "chart_type": chart_type,
        "price_scale": price_scale,
        "up_color": up_color,
        "down_color": down_color,
        "line_color": line_color,
        "ma_periods": ma_periods,
        "ma_colors": ma_colors,
        "ma_type": ma_type,
        "overlay_symbol": overlay_symbol,
        "overlay_color": overlay_color,
    }


def _format_trade_moment(dt):
    """Formats an entry/exit datetime for a marker's hover text - just
    the date if `dt` has no real time-of-day attached, otherwise the
    date AND the actual execution time. A CSV import (Fidelity/Schwab
    exports are date-only) or anything recorded before SnapTrade's real
    timestamps existed always lands on exact midnight - a real stock
    trade essentially never executes at literally 00:00:00, so that's
    used as the signal that no genuine time is known here, rather than
    tracking a separate has-time flag alongside every date."""
    if dt.time() == dtime(0, 0):
        return f"{dt:%b %d, %Y}"
    return f"{dt:%b %d, %Y %I:%M %p}"


def _format_price_for_header(value):
    if value is None or pd.isna(value):
        return "N/A"
    return f"{value:,.2f}"


def _format_volume_for_header(value):
    if value is None or pd.isna(value):
        return "N/A"
    if value >= 1e9:
        return f"{value / 1e9:.1f}B"
    if value >= 1e6:
        return f"{value / 1e6:.1f}M"
    if value >= 1e3:
        return f"{value / 1e3:.1f}K"
    return f"{value:,.0f}"


def _summary_header_text(history, symbol, interval_label):
    """
    A frozen, one-line version of the interactive chart's own live
    "summary line" (see chart_component/index.html's showDailyInfo()) -
    same wording/format, but for the LAST real bar in `history` instead
    of whichever bar the cursor is hovering, since a static PNG has no
    cursor. Used for the archived Logbook/Trade Review/tweet images,
    which otherwise had no way to show what the chart itself is looking
    at (which day, and its OHLC) - only the interactive version had that.
    """
    last = history.iloc[-1]
    date_str = f"{last.name.strftime('%b')} {last.name.day}, {last.name.year}"
    parts = [
        f"{symbol} · {interval_label}",
        date_str,
        f"O {_format_price_for_header(last['Open'])}",
        f"H {_format_price_for_header(last['High'])}",
        f"L {_format_price_for_header(last['Low'])}",
        f"C {_format_price_for_header(last['Close'])}",
        f"V {_format_volume_for_header(last['Volume'])}",
    ]
    text = "    ".join(parts)

    if len(history) >= 2:
        prev_close = history.iloc[-2]["Close"]
        chg = last["Close"] - prev_close
        pct = (chg / prev_close) * 100 if prev_close else None
        if pct is not None and not pd.isna(pct):
            sign = "+" if chg >= 0 else ""
            color = GOOD_COLOR if chg >= 0 else CRITICAL_COLOR
            text += (
                f"    <span style='color:{color}'>"
                f"Chg {sign}{_format_price_for_header(chg)}"
                f"    Chg% {sign}{pct:.2f}%</span>"
            )
    return text


# Every guide line build_figure() draws ITSELF (the trade's day/price lines,
# the Stop and Plan lines) is tagged with this shape name. The chart
# component reports every shape on the chart back to Python as "your
# drawings" whenever you edit one - without this tag it couldn't tell the
# app's own guide lines from lines YOU drew, and saved the guide lines of
# whatever trade was on screen as permanent drawings (which then showed up,
# as thin solid lines, on every other chart of that ticker). The component
# skips shapes carrying this name (see currentDrawingsList() in
# chart_component/index.html).
AUTO_GUIDE_SHAPE_NAME = "auto_guide"

# About 5mm on screen. Browsers treat 1mm as ~3.78 CSS pixels (a CSS inch
# is always 96 pixels), so 5mm is ~19 pixels - the gap between a candle
# and its buy/sell arrow in _add_fill_arrows().
FILL_ARROW_GAP_PX = 19
FILL_ARROW_SIZE_PX = 18

# The small price line drawn at each fill's price: 2 pixels thick, and
# reaching 2mm (~7.5px) past BOTH sides of the candle. A candle's body is
# about 56% as wide as the spacing between two bars (measured from a real
# render), so the line's total length is 0.56 x bar spacing + 4mm.
# FILL_LINE_WIDTH is the line's thickness; the other two are used by
# chart_component/index.html (which re-measures bar spacing on every
# zoom) and here for a starting length before that runs.
FILL_LINE_WIDTH = 2
FILL_LINE_MARGIN_PX = 7.5
CANDLE_WIDTH_FRACTION = 0.56
# Final tweak: the whole line is then shortened by 20% (x 0.8) - it
# looked too long at the full candle-width-plus-4mm length.
FILL_LINE_LENGTH_SCALE = 0.8
FILL_LINE_START_LENGTH_PX = (30 * CANDLE_WIDTH_FRACTION + 2 * FILL_LINE_MARGIN_PX) * FILL_LINE_LENGTH_SCALE


def _add_fill_arrows(fig, fit_payload, history, fills, interval):
    """
    Draws one arrow per (bar, buy-or-sell) for the given fills: a green
    arrow 5mm ABOVE that bar's candle for buys, pointing DOWN at it, and a
    red arrow 5mm BELOW it for sells, pointing UP at it. Each fill also
    gets a short horizontal line at its exact price (see FILL_LINE_WIDTH). Hovering an arrow shows the date, shares and
    price of every fill it stands for (several fills on the same bar and
    side share one arrow, listed together, so the chart doesn't stack
    arrows on top of each other).

    These are Plotly "annotations" (text labels placed on the chart),
    not plotted markers, on purpose: an annotation's `yshift` moves it a
    fixed number of SCREEN PIXELS from its anchor point, so the 5mm gap
    stays 5mm whether you're zoomed in or out. A normal marker can only
    be placed at a price, and a price gap shrinks or grows as the
    y-axis rescales. The arrow itself is just the text character
    "▲"/"▼" drawn in the right color.

    Also feeds fit_payload (what the interactive chart uses to pick its
    y-axis range as you zoom) a few percent of extra headroom above
    each buy bar and below each sell bar, so an arrow on the highest
    or lowest candle isn't cut off at the edge of the panel.
    """
    groups = {}  # (bar timestamp, "buy"/"sell") -> the fills it stands for
    for fill in fills:
        fill_time = pd.Timestamp(fill["date"])
        position = history.index.searchsorted(fill_time, side="right") - 1
        if position < 0:
            continue  # this fill happened before the first loaded bar
        bar_time = history.index[position]
        # A daily chart needs an exact same-day bar (a fill dated after
        # the last loaded day shouldn't be pinned onto it); coarser
        # timeframes legitimately have the fill fall INSIDE a bar.
        if interval == "1d" and bar_time.date() != fill_time.date():
            continue
        groups.setdefault((bar_time, fill["side"]), []).append(fill)

    headroom_above = {"x": [], "lo": [], "hi": []}
    headroom_below = {"x": [], "lo": [], "hi": []}
    line_points = {"buy": ([], []), "sell": ([], [])}  # side -> (bar times, prices)
    for (bar_time, side), group in groups.items():
        is_buy = side == "buy"
        bar = history.loc[bar_time]
        # Fills at the very same price are really one order that got
        # split up (a 300 + a 550 sell both at $57.00 is "850 @ $57.00"),
        # so add their shares together first.
        shares_at_price = {}
        for f in group:
            shares_at_price[f["price"]] = shares_at_price.get(f["price"], 0) + f["quantity"]
        total_shares = sum(shares_at_price.values())
        for price in shares_at_price:  # one price line per distinct price
            line_points[side][0].append(bar_time.to_pydatetime())
            line_points[side][1].append(float(price))
        if len(shares_at_price) == 1:
            price = next(iter(shares_at_price))
            detail = f"{total_shares:,.0f} shares @ ${price:,.2f}"
        else:  # genuinely different prices on this bar/side: the total, then each price
            detail = f"{total_shares:,.0f} shares total<br>" + "<br>".join(
                f"{qty:,.0f} sh @ ${price:,.2f}" for price, qty in shares_at_price.items())
        hover = f"<b>{'Bought' if is_buy else 'Sold'}</b> · {_format_trade_moment(group[0]['date'])}<br>{detail}"
        color = BUY_ARROW_COLOR if is_buy else SELL_ARROW_COLOR
        fig.add_annotation(
            # .to_pydatetime(): a pandas Timestamp can't be turned into
            # JSON by the PNG renderer (see add_trade_price_line above).
            x=bar_time.to_pydatetime(), xref="x", y=float(bar["High"] if is_buy else bar["Low"]), yref="y",
            text="▼" if is_buy else "▲", showarrow=False, font=dict(color=color, size=FILL_ARROW_SIZE_PX),
            # The gap is measured to the arrow's NEAR edge: half the
            # arrow's own height gets added on top of the 5mm.
            yshift=(1 if is_buy else -1) * (FILL_ARROW_GAP_PX + FILL_ARROW_SIZE_PX // 2),
            hovertext=hover, hoverlabel=dict(bgcolor=color, font=dict(color="#ffffff", size=12)),
            captureevents=True,
        )
        target = headroom_above if is_buy else headroom_below
        extreme = bar["High"] * 1.05 if is_buy else bar["Low"] * 0.95
        target["x"].append(bar_time.isoformat())
        target["lo"].append(float(extreme))
        target["hi"].append(float(extreme))
    for series in (headroom_above, headroom_below):
        if series["x"]:
            fit_payload["price"].append(series)

    # The price lines are "line-ew" markers (east-west lines): unlike a
    # chart shape, a marker's size is in PIXELS, which is what lets the
    # line stay 2mm clear of the candle on each side. The interactive
    # chart re-measures bar spacing on every zoom and resizes these
    # (sizeFillLines() in chart_component/index.html, which finds them
    # by meta="fill_line" and uses the two bar times below to measure).
    for side, color in (("buy", BUY_ARROW_COLOR), ("sell", SELL_ARROW_COLOR)):
        times, prices = line_points[side]
        if not times:
            continue
        fig.add_trace(go.Scatter(
            x=times, y=prices, mode="markers",
            marker=dict(symbol="line-ew", size=FILL_LINE_START_LENGTH_PX, color=color,
                        line=dict(width=FILL_LINE_WIDTH, color=color)),
            showlegend=False, hoverinfo="skip", name=f"{side} price", meta="fill_line",
        ), row=1, col=1)
    if len(history.index) >= 2:
        fit_payload["meta"]["bar_gap"] = [history.index[-2].isoformat(), history.index[-1].isoformat()]


def build_figure(symbol, history, entry_point, settings, overlay_history=None, entry_label="Entry", interval="1d",
                  visible_range=None, stop_loss=None, drawings=None, bake_arrow_traces=True,
                  show_earnings_flag=False, conn=None, plan_entry_price=None, plan_stop_price=None,
                  show_earnings_markers=False, include_summary_header=False, fills=None):
    """
    Builds the go.Figure for a price chart: candlestick or line, moving
    averages, an entry marker (plus an exit marker and connecting line if
    the trade is already closed), a volume panel, and an optional overlay
    ticker plotted against its own secondary price scale (see
    secondary_y in the subplot specs below - a straight dollar-for-dollar
    comparison against the primary symbol's scale wouldn't mean much,
    since two different stocks are rarely anywhere near the same price).

    `entry_point["exits"]`, if present and longer than one item, draws
    ONE exit marker per actual sell instead of the usual single marker -
    see pages/1_Trade_Analyzer.py's Review Session, where a buy lot
    exited across several sells on different days is reviewed as one
    combined step but should still show every real action taken on the
    chart, not just a single blended average.

    Returns `(fig, fit_payload)` - `fig` gets rendered via
    render_interactive_chart() (or, for a static image, render_png());
    `fit_payload` is a plain-JSON record of the real price/volume/overlay
    data render_interactive_chart()'s zoom handler needs to refit each
    y-axis as you scroll/pan (callers that don't need interactivity, like
    build_archive_snapshot(), can ignore it).

    `fills`, if given, is a list of {"date", "side" ("buy"/"sell"),
    "quantity", "price"} dicts - every individual buy/sell on this
    ticker, drawn by _add_fill_arrows() as green up-arrows (buys) 5mm
    above the candle and red down-arrows (sells) 5mm below it, each with
    hover text. Used by the Review Session's per-ticker overview chart,
    which passes entry_label="Added" too so the usual single-trade
    entry/exit markers stay off (they'd be redundant with these).

    `entry_label` names that marker - "Entry" for a real trade (the
    default), or something like "Added" for a watchlist ticker with no
    actual trade behind it. `interval` (the same string passed to
    fetch_history) decides which non-trading-day gaps get hidden - see
    _compute_rangebreaks(). `visible_range`, if given, is an
    (start, end) tuple setting the chart's initial zoomed-in view - useful
    when `history` itself covers a much wider window than should be shown
    by default (see FETCH_BUFFER_MULTIPLIER), so there's real data to
    scroll/zoom into on either side without an immediate empty edge.
    `stop_loss`, if given, draws a thin grey line at that price - only
    open positions have one (see database.get_stop_loss()).

    `plan_entry_price`/`plan_stop_price`, if given, draw a green/red line
    the same way - a watchlist ticker's saved "trading plan for next
    time" (see database.get_logbook_entry()'s plan_entry_price/
    plan_stop_price and pages/2_Shortlist.py's render_journal_box()).
    Independent of each other - either can be set without the other.

    `include_summary_header`, if True, bakes a frozen version of the
    interactive chart's live OHLC "summary line" (symbol/date/O/H/L/C/
    V/Chg) into the figure itself, for the LAST bar in `history` - see
    _summary_header_text(). Only the static-image builders
    (build_archive_snapshot(), build_trade_review_snapshot()) pass True;
    the interactive chart leaves this False since it already shows this
    same information in its own live, cursor-driven summary line
    (chart_component/index.html's #summary div) - baking it into the
    figure too would just duplicate it.

    `drawings`, if given, is a symbol's saved line/rect/arrow_up/
    arrow_down shapes (see database.get_drawings()). Line/rect ones are
    always baked in here, as native Plotly shapes. Up/down arrow
    markers are baked in too, but ONLY when `bake_arrow_traces` is True
    (the default) - meant for the ARCHIVED snapshot image
    (build_archive_snapshot(), which has no JS runtime to add anything
    client-side). The interactive chart component draws its own arrow
    markers client-side from the raw `drawings` list (see
    chart_component/index.html), so its callers pass
    `bake_arrow_traces=False` - baking them in too would make every
    single arrow placed/erased change this figure's data, which forces
    an unnecessary full chart rebuild (and a fresh price-history fetch)
    on every click instead of just a lightweight client-side redraw.

    `show_earnings_flag`, if True, adds an "earnings within 10 days"
    badge to the chart component's status bar (see
    next_earnings_badge_info() and chart_component/index.html's
    showDailyInfo()) - only the guided Journal Session passes this,
    so free-browsing a chart elsewhere in the app doesn't show it.
    Requires `conn` when True (falls back to database.get_connection()
    if not given).

    `show_earnings_markers`, if True, is a DIFFERENT feature from
    `show_earnings_flag` above - not a status-bar warning about an
    UPCOMING release, but a small red circled "E" marker plotted
    directly on the chart (see fetch_earnings_dates_in_range()) for
    EVERY earnings release, past or future, that falls within the
    visible window - useful context when reviewing a closed trade for
    understanding a big price move. Only Trade Analyzer's single-trade
    view and Review Session pass this (see pages/1_Trade_Analyzer.py's
    render_trade_chart()) - the Journal Session's watchlist-planning
    chart doesn't, since it isn't reviewing a past trade.
    """
    entry_date = entry_point["entry_date"]
    buy_price = entry_point["buy_price"]
    exit_date = entry_point.get("exit_date")
    sell_price = entry_point.get("sell_price")
    is_closed = exit_date is not None and sell_price is not None

    # For a LONG trade the entry event is a buy and the exit is a sell,
    # so the entry marker is an up-triangle. For a SHORT trade it's the
    # other way around: the entry event is the short SALE (an up-front
    # sell) and the exit is buying it back to cover - so the triangle
    # directions swap. `buy_price`/`sell_price` keep their names either
    # way (see match_trades_lifo() in analyze_trades.py for why), but
    # which one lines up with entry_date vs exit_date flips too.
    direction = entry_point.get("direction", "LONG")
    entry_symbol = "triangle-down" if direction == "SHORT" else "triangle-up"
    exit_symbol = "triangle-up" if direction == "SHORT" else "triangle-down"
    # The entry/exit arrows are colored by SIDE, not by how the trade
    # turned out: green for a buy, red for a sell - same colors as the
    # overview chart's arrows (BUY_ARROW_COLOR/SELL_ARROW_COLOR). A LONG
    # buys to enter and sells to exit; a SHORT sells to enter and buys
    # back to exit, so its colors swap. (The dotted line BETWEEN the two
    # arrows still shows the win/loss outcome color.)
    entry_arrow_color = SELL_ARROW_COLOR if direction == "SHORT" else BUY_ARROW_COLOR
    exit_arrow_color = BUY_ARROW_COLOR if direction == "SHORT" else SELL_ARROW_COLOR

    ma_periods = settings["ma_periods"]
    ma_colors = settings["ma_colors"]

    if is_closed:
        outcome_color = win_loss_color(sell_price >= buy_price)
    else:
        outcome_color = CATEGORICAL_PALETTE[0]

    has_overlay = overlay_history is not None and not overlay_history.empty

    # A plain-JSON (not Plotly's own, sometimes binary-encoded, figure
    # JSON) record of what the price/volume/overlay axes should fit at
    # any given visible time window - built directly from this data, not
    # by trying to parse Plotly's serialized traces back apart in
    # JavaScript. render_interactive_chart()'s zoom handler uses this to
    # recompute each y-axis range as you scroll/pan through time.
    fit_payload = {"price": [], "volume": [], "overlay": []}

    # Every bar's own OHLC/volume/change numbers, plain-JSON - this is
    # what feeds the live summary line shown above the chart in
    # render_interactive_chart(): as the crosshair moves, the summary
    # updates to whichever bar the cursor is nearest, without trying to
    # parse Plotly's own compact-encoded trace data back apart in JS.
    # Chg/Chg% are close-over-close from the previous bar.
    daily_change = history["Close"].diff()
    daily_change_pct = history["Close"].pct_change() * 100
    def _clean(series):
        return [None if pd.isna(v) else float(v) for v in series]
    fit_payload["daily"] = {
        "x": [ts.isoformat() for ts in history.index],
        "open": _clean(history["Open"]),
        "high": _clean(history["High"]),
        "low": _clean(history["Low"]),
        "close": _clean(history["Close"]),
        "volume": _clean(history["Volume"]),
        "chg": _clean(daily_change),
        "pct": _clean(daily_change_pct),
    }
    fit_payload["meta"] = {
        "symbol": symbol,
        "interval_label": INTERVAL_LABELS.get(interval, interval),
    }
    if show_earnings_flag:
        earnings_conn = conn if conn is not None else database.get_connection()
        earnings_info = next_earnings_badge_info(earnings_conn, symbol)
        if earnings_info is not None:
            fit_payload["meta"]["earnings"] = earnings_info

    # secondary_y=True on row 1 only is what makes an overlay ticker's
    # own price scale possible below - row 2 (volume) never needs one.
    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True,
        row_heights=[0.75, 0.25], vertical_spacing=0.03,
        specs=[[{"secondary_y": True}], [{}]],
    )

    for drawing in (drawings or []):
        if drawing["type"] not in ("line", "rect"):
            continue  # arrow_up/arrow_down are handled separately below - not a real Plotly shape type
        shape_kwargs = dict(
            type=drawing["type"], x0=drawing["x0"], y0=drawing["y0"], x1=drawing["x1"], y1=drawing["y1"],
            line=dict(color=drawing["color"], width=drawing["width"]), opacity=drawing["opacity"],
        )
        if drawing["type"] == "rect":
            shape_kwargs["fillcolor"] = drawing["color"]
        fig.add_shape(row=1, col=1, **shape_kwargs)

    # Up/down arrow markers aren't a real Plotly shape type (only
    # line/rect/circle/path are), so they're plotted the same way as
    # the entry/exit markers elsewhere in this file: a Scatter trace
    # using triangle-up/triangle-down marker symbols. The interactive
    # chart component re-draws these itself as you add/move/erase them
    # (see chart_component/index.html) - rendering them here too is
    # what makes them show up in the non-interactive archived Logbook
    # snapshot (build_archive_snapshot()), which has no JS runtime to
    # draw anything client-side.
    if bake_arrow_traces:
        for arrow_symbol, drawing_type in (("triangle-up", "arrow_up"), ("triangle-down", "arrow_down")):
            arrows = [d for d in (drawings or []) if d["type"] == drawing_type]
            if not arrows:
                continue
            fig.add_trace(go.Scatter(
                x=[d["x0"] for d in arrows], y=[d["y0"] for d in arrows], mode="markers",
                marker=dict(
                    symbol=arrow_symbol, size=[d["width"] * 5 + 6 for d in arrows],
                    color=[d["color"] for d in arrows], opacity=[d["opacity"] for d in arrows],
                ),
                showlegend=False, name=f"__{drawing_type}",
            ), row=1, col=1)

    fit_payload["price"].append({
        "x": [ts.isoformat() for ts in history.index],
        "lo": history["Low"].tolist(), "hi": history["High"].tolist(),
    })
    fit_payload["volume"].append({
        "x": [ts.isoformat() for ts in history.index],
        "lo": history["Volume"].tolist(), "hi": history["Volume"].tolist(),
    })

    # Entry/exit/"Added" markers sit in a fixed band near the bottom of
    # the price panel (just above the volume panel) instead of at the
    # trade's actual price - they used to sit right on the candles at
    # whatever price the trade happened to be at, which could land
    # anywhere in the panel and get lost among the candles/MAs.
    #
    # This value is NOT fed into fit_payload - render_interactive_chart's
    # fitYAxes() deliberately ignores it and instead repositions the
    # marker trace(s) itself, dynamically, just below whatever the price
    # axis's range already ended up being from the real candles alone
    # (see repositionMarkers() there). Including this point in the fit
    # calculation was tried first and was a real bug: since it sits well
    # below the actual candles, the axis stretched down to fit it too,
    # squashing the real price action into a thin band at the top of the
    # chart instead of using the full height.
    #
    # This Python-computed value is still what's actually used for the
    # non-interactive archived Logbook snapshot (build_archive_snapshot),
    # which has no JS runtime to reposition anything after the fact -
    # scoped to `visible_range` (the window actually shown), not the
    # full fetched history (which reaches further back than what's
    # visible - see FETCH_BUFFER_MULTIPLIER), so it lands close to right
    # for whatever's actually on screen instead of some old, unrelated
    # low from months before the visible window.
    range_history = history
    if visible_range is not None:
        windowed = history[(history.index >= visible_range[0]) & (history.index <= visible_range[1])]
        if not windowed.empty:
            range_history = windowed
    marker_y = range_history["Low"].min() - (range_history["High"].max() - range_history["Low"].min()) * 0.08

    if settings["chart_type"] == "Candlestick":
        fig.add_trace(go.Candlestick(
            x=history.index,
            open=history["Open"], high=history["High"],
            low=history["Low"], close=history["Close"],
            name=symbol,
            increasing_line_color=settings["up_color"], increasing_fillcolor=settings["up_color"],
            decreasing_line_color=settings["down_color"], decreasing_fillcolor=settings["down_color"],
            showlegend=False,
        ), row=1, col=1)
    else:
        fig.add_trace(go.Scatter(
            x=history.index, y=history["Close"], mode="lines",
            line=dict(color=settings["line_color"], width=2),
            name=symbol, showlegend=False,
        ), row=1, col=1)
    for period in ma_periods:
        if f"MA{period}" not in history.columns:
            continue  # fetch_history was called with a different set of periods
        fig.add_trace(go.Scatter(
            x=history.index, y=history[f"MA{period}"], mode="lines",
            line=dict(color=ma_colors[period], width=1.5),
            name=f"{period}-period MA",
            hovertemplate="%{x|%b %d, %Y}: $%{y:,.2f}<extra></extra>",
        ), row=1, col=1)

    def _add_trade_day_line(date):
        """A thin light-grey vertical guide line at `date`, spanning the
        FULL figure height (yref="paper" ignores row boundaries - 0 is
        the very bottom of the volume panel, 1 is the very top of the
        price panel) - makes the exact day a buy/sell happened easy to
        pick out at a glance, instead of having to carefully trace the
        small triangle marker down to the candle directly below it."""
        fig.add_shape(
            type="line", xref="x", yref="paper", x0=date, x1=date, y0=0, y1=1,
            line=dict(color=MUTED_COLOR, width=1, dash="dot"), opacity=0.4,
            name=AUTO_GUIDE_SHAPE_NAME,
        )

    def _add_trade_price_line(price, color, start_date):
        """The same guide-line idea as _add_trade_day_line() above, just
        horizontal instead of vertical - at `price`, confined to the
        price panel's own y-axis ("y", row 1's primary axis - a price
        level means nothing on the volume panel's own scale below it).
        Makes it easy to see where a buy/sell price sits relative to
        where the stock trades afterward, not just which day it
        happened. Starts at `start_date` (the actual day of that
        buy/sell - a line before the trade even happened would be
        meaningless) and runs to the right edge of `visible_range` (the
        same window right_margin_timedelta() already pads past the last
        real candle for every caller of this function - see
        pages/1_Trade_Analyzer.py's render_trade_chart() and this
        module's build_trade_review_snapshot()/build_archive_snapshot())
        - reaching all the way to the actual edge of the chart, not just
        the last candle with real data, which used to leave this line
        falling noticeably short of the right edge. Falls back to
        history.index.max() (needing .to_pydatetime() - it's a pandas
        Timestamp, which kaleido's PNG renderer can't JSON-serialize,
        unlike entry_date/exit_date here) for the rare caller that
        doesn't pass visible_range at all. Uses real data x-coordinates
        (xref="x") either way, not _add_trade_day_line()'s xref="paper" -
        visible_range is itself in data coordinates. `color` is GOOD_
        COLOR for a buy_price line, CRITICAL_COLOR for a sell_price
        line - a fixed buy-vs-sell convention (matching how every
        broker/charting platform colors a buy green and a sell red),
        NOT the win/loss outcome_color the marker triangles use - a
        losing trade's buy line is still green, its sell line still
        red."""
        right_edge = visible_range[1] if visible_range is not None else history.index.max().to_pydatetime()
        fig.add_shape(
            type="line", xref="x", yref="y", x0=start_date, x1=right_edge,
            y0=price, y1=price, line=dict(color=color, width=1, dash="dot"), opacity=0.5,
            name=AUTO_GUIDE_SHAPE_NAME,
        )

    exits = entry_point.get("exits")
    if is_closed and exits and len(exits) > 1:
        # A buy lot sold off across several SELL transactions on
        # different days, reviewed together as one combined step (see
        # pages/1_Trade_Analyzer.py's _group_trades_into_lots()) - one
        # exit marker per ACTUAL sell instead of a single marker at the
        # blended average price/date `sell_price`/`exit_date` work out
        # to elsewhere in this function. The entry marker is drawn once
        # here (not once per leg - would just stack identical markers on
        # top of each other), then one line+marker trace per exit, each
        # colored by THAT leg's own win/loss (not the combined trade's
        # overall outcome_color, which could be green even if one
        # individual exit actually lost).
        fig.add_trace(go.Scatter(
            x=[entry_date], y=[marker_y], mode="markers",
            marker=dict(size=14, symbol=entry_symbol, color=entry_arrow_color),
            name=entry_label, showlegend=False, meta="entry_exit_marker",
            text=[f"{entry_label}<br>{_format_trade_moment(entry_date)} · ${buy_price:,.2f}"],
            hovertemplate="%{text}<extra></extra>",
        ), row=1, col=1)
        _add_trade_day_line(entry_date)
        _add_trade_price_line(buy_price, GOOD_COLOR, entry_date)
        for exit_event in exits:
            exit_price = exit_event["price"]
            pl_per_share = (exit_price - buy_price) if direction != "SHORT" else (buy_price - exit_price)
            leg_color = win_loss_color(pl_per_share >= 0)
            entry_value, exit_value = (exit_price, buy_price) if direction == "SHORT" else (buy_price, exit_price)
            fig.add_trace(go.Scatter(
                x=[entry_date, exit_event["date"]], y=[marker_y, marker_y],
                mode="lines+markers",
                line=dict(color=leg_color, width=2, dash="dot"),
                # size 0 on the entry-side point - the real entry marker
                # is already drawn above; this trace exists for the line
                # and the exit-side marker only.
                marker=dict(size=[0, 14], symbol=["circle", exit_symbol], color=exit_arrow_color),
                name="Exit", showlegend=False, meta="entry_exit_marker",
                text=[
                    "",
                    f"Exit ({exit_event['quantity']:,.0f} sh)<br>{_format_trade_moment(exit_event['date'])} · "
                    f"${exit_value:,.2f}<br>{'+' if pl_per_share >= 0 else ''}${pl_per_share:,.2f}/share",
                ],
                hovertemplate="%{text}<extra></extra>",
            ), row=1, col=1)
            _add_trade_day_line(exit_event["date"])
            _add_trade_price_line(exit_price, CRITICAL_COLOR, exit_event["date"])
    elif is_closed:
        # sell_price - buy_price is the per-share profit regardless of
        # direction - for a LONG that's literally sell minus buy; for a
        # SHORT, "sell_price" is the up-front short sale and "buy_price"
        # is the later cover, so a cheaper cover than the original sale
        # (a profit) already comes out positive the same way.
        pl_per_share = sell_price - buy_price
        entry_value, exit_value = (sell_price, buy_price) if direction == "SHORT" else (buy_price, sell_price)
        fig.add_trace(go.Scatter(
            x=[entry_date, exit_date], y=[marker_y, marker_y],
            mode="lines+markers",
            line=dict(color=outcome_color, width=2, dash="dot"),
            marker=dict(size=14, symbol=[entry_symbol, exit_symbol], color=[entry_arrow_color, exit_arrow_color]),
            name="Entry / Exit", showlegend=False, meta="entry_exit_marker",
            text=[
                f"{entry_label}<br>{_format_trade_moment(entry_date)} · ${entry_value:,.2f}",
                f"Exit<br>{_format_trade_moment(exit_date)} · ${exit_value:,.2f}<br>"
                f"{'+' if pl_per_share >= 0 else ''}${pl_per_share:,.2f}/share",
            ],
            hovertemplate="%{text}<extra></extra>",
        ), row=1, col=1)
        _add_trade_day_line(entry_date)
        _add_trade_day_line(exit_date)
        _add_trade_price_line(buy_price, GOOD_COLOR, entry_date)
        _add_trade_price_line(sell_price, CRITICAL_COLOR, exit_date)
    elif entry_label != "Added":
        # No marker at all for a plain watchlist ticker ("Added") - a
        # watchlist add isn't a real trade, and the arrow was clutter
        # on a chart that has no actual entry to point at. Still drawn
        # for an open position ("Entry"/"Short Entry") - that IS a real
        # trade, just not closed yet.
        hover_text = f"{entry_label}<br>{_format_trade_moment(entry_date)} · ${buy_price:,.2f}"
        fig.add_trace(go.Scatter(
            x=[entry_date], y=[marker_y], mode="markers",
            marker=dict(size=14, symbol=entry_symbol, color=entry_arrow_color),
            name=entry_label, showlegend=False, meta="entry_exit_marker",
            text=[hover_text],
            hovertemplate="%{text}<extra></extra>",
        ), row=1, col=1)

    if show_earnings_markers:
        earnings_dates = fetch_earnings_dates_in_range(
            symbol, range_history.index.min().date(), range_history.index.max().date())
        if earnings_dates:
            # A band BELOW the entry/exit markers (a bigger downward
            # offset than marker_y's own 0.08 - see its own comment
            # above) so the two never visually collide on a date they
            # share. Not fed into fit_payload, same reasoning as
            # marker_y itself - see repositionMarkers() in
            # chart_component/index.html for how this gets kept in
            # that same relative band as the user pans/zooms.
            earnings_marker_y = marker_y - (range_history["High"].max() - range_history["Low"].min()) * 0.06
            fig.add_trace(go.Scatter(
                x=earnings_dates, y=[earnings_marker_y] * len(earnings_dates),
                mode="markers+text",
                marker=dict(symbol="circle-open", size=16, color="red", line=dict(width=2, color="red")),
                text=["E"] * len(earnings_dates), textfont=dict(color="red", size=10),
                textposition="middle center", name="Earnings", showlegend=False, meta="earnings_marker",
                hovertemplate="Earnings release<br>%{x|%b %d, %Y}<extra></extra>",
            ), row=1, col=1)

    if fills:
        _add_fill_arrows(fig, fit_payload, history, fills, interval)

    if stop_loss is not None:
        fig.add_hline(
            y=stop_loss, row=1, col=1,
            line=dict(color=MUTED_COLOR, width=1, dash="dot"),
            name=AUTO_GUIDE_SHAPE_NAME, annotation_text="Stop", annotation_position="top left",
            annotation_font=dict(color=MUTED_COLOR, size=10),
        )

    # Same (possibly customized) green/red used for a winning/losing
    # trade elsewhere in the app (see win_loss_color()) - dashed rather
    # than the real Stop line's dotted style, so a watchlist ticker that
    # someday becomes an open position with both a real stop AND a
    # leftover plan doesn't show two visually identical grey lines.
    if plan_entry_price is not None:
        fig.add_hline(
            y=plan_entry_price, row=1, col=1,
            line=dict(color=win_loss_color(True), width=1, dash="dash"),
            name=AUTO_GUIDE_SHAPE_NAME, annotation_text="Plan Entry", annotation_position="top left",
            annotation_font=dict(color=win_loss_color(True), size=10),
        )
    if plan_stop_price is not None:
        fig.add_hline(
            y=plan_stop_price, row=1, col=1,
            line=dict(color=win_loss_color(False), width=1, dash="dash"),
            name=AUTO_GUIDE_SHAPE_NAME, annotation_text="Plan Stop", annotation_position="top left",
            annotation_font=dict(color=win_loss_color(False), size=10),
        )

    # Volume panel - bars colored the same up/down as the candles
    # would be conventionally (green/red), which is deliberately
    # different from this chart's own blue/pink candle colors,
    # matching the DeepVue reference.
    volume_colors = [
        VOLUME_UP_COLOR if close >= open_ else VOLUME_DOWN_COLOR
        for open_, close in zip(history["Open"], history["Close"])
    ]
    fig.add_trace(go.Bar(
        x=history.index, y=history["Volume"],
        marker_color=volume_colors,
        name="Volume", showlegend=False,
        hovertemplate="%{x|%b %d, %Y}: %{y:,.0f}<extra></extra>",
    ), row=2, col=1)
    volume_ma = history["Volume"].rolling(50, min_periods=1).mean()
    fig.add_trace(go.Scatter(
        x=history.index, y=volume_ma, mode="lines",
        line=dict(color=CHART_TEXT_COLOR, width=1.5),
        name="Avg Volume", showlegend=False,
        hovertemplate="%{x|%b %d, %Y}: %{y:,.0f}<extra></extra>",
    ), row=2, col=1)

    # An overlay ticker gets its own line on a SECOND price scale (see
    # secondary_y above), not a % change conversion - two different
    # stocks' raw dollar prices are never expected to land in the same
    # range, so sharing the primary axis would squash one of them flat.
    if has_overlay:
        fit_payload["overlay"].append({
            "x": [ts.isoformat() for ts in overlay_history.index],
            "lo": overlay_history["Close"].tolist(), "hi": overlay_history["Close"].tolist(),
        })
        fig.add_trace(go.Scatter(
            x=overlay_history.index, y=overlay_history["Close"], mode="lines",
            line=dict(color=settings["overlay_color"], width=2, dash="dash"),
            name=settings["overlay_symbol"],
            hovertemplate="%{x|%b %d, %Y}: $%{y:,.2f}<extra></extra>",
        ), row=1, col=1, secondary_y=True)

    # A large, faint watermark of the symbol behind the price panel.
    fig.add_annotation(
        text=symbol, xref="x domain", yref="y domain", x=0.5, y=0.5,
        showarrow=False, font=dict(size=72, color=WATERMARK_COLOR),
    )

    # Right-edge colored badges: current price + each moving average's
    # latest value, in that line's own color - a distinctive DeepVue touch.
    last_price = history["Close"].iloc[-1]
    fig.add_annotation(
        x=1, xref="x domain", y=last_price, yref="y",
        text=f"{last_price:,.2f}", showarrow=False, xanchor="left",
        font=dict(color=BADGE_TEXT_COLOR, size=11),
        bgcolor=outcome_color, borderpad=3,
    )
    for period in ma_periods:
        col_name = f"MA{period}"
        if col_name not in history.columns:
            continue
        last_ma = history[col_name].iloc[-1]
        if pd.isna(last_ma):
            continue
        fig.add_annotation(
            x=1, xref="x domain", y=last_ma, yref="y",
            text=f"{last_ma:,.2f}", showarrow=False, xanchor="left",
            font=dict(color=BADGE_TEXT_COLOR, size=11),
            bgcolor=ma_colors[period], borderpad=3,
        )

    if include_summary_header:
        # Anchored at the SAME paper y (1.02) the MA legend uses just
        # below, then lifted a fixed PIXEL amount above it via yshift -
        # deliberately not a bigger fraction like y=1.15 instead: paper
        # y/1 here spans the full two-row (price+volume) figure, so a
        # fraction that looks like a small nudge is actually a much
        # bigger pixel jump than it looks, and one attempt at y=1.15
        # pushed the text entirely off the top of the canvas (invisible,
        # not just misplaced) - a pixel-based yshift keeps this exact
        # regardless of how tall the combined subplot domain is.
        fig.add_annotation(
            x=0, xref="paper", y=1.02, yref="paper", xanchor="left", yanchor="bottom", yshift=22,
            text=_summary_header_text(history, symbol, INTERVAL_LABELS.get(interval, interval)),
            showarrow=False, align="left", font=dict(color=CHART_TEXT_COLOR, size=13),
        )

    fig.update_layout(
        height=560,
        # The overlay's own axis needs room on the left when it's
        # active; otherwise there's nothing over there since the price
        # scale itself lives on the right (see the side="right" update
        # below) - no need to reserve the space when it's not in use.
        margin=dict(t=55 if include_summary_header else 30, b=35, l=50 if has_overlay else 10, r=60),
        yaxis_title="Price ($)",
        yaxis_type="log" if settings["price_scale"] == "Log" else "linear",
        font=dict(color=CHART_TEXT_COLOR),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
        # Without this, a click-drag (and on many browsers, a two-finger
        # trackpad swipe) defaults to drawing a rectangular zoom-select
        # box instead of panning - "pan" is what actually lets you slide
        # back and forth through time.
        dragmode="pan",
        # "x" fires a hover event for whichever bar the crosshair's
        # vertical line is over, based on x-position alone - not
        # "closest" (nearest point counting BOTH x and y distance),
        # which used to mean the OHLC summary line below only updated
        # when the cursor was also close to that bar's actual price,
        # not just lined up with it.
        hovermode="x",
    )
    # The soft gradient behind everything (see add_gradient_background()) -
    # same height/margins as the update_layout call just above.
    add_gradient_background(fig, 560, top_margin=55 if include_summary_header else 30, bottom_margin=35)
    # A light dotted crosshair that follows the cursor (not snapped to
    # the nearest candle) across the full height/width of the chart -
    # showspikes/spikemode="across" is what draws the actual lines;
    # SPIKE_COLOR/SPIKE_DASH are shared by both axes so the vertical and
    # horizontal lines match.
    fig.update_xaxes(
        gridcolor=GRIDLINE_COLOR, showgrid=True, zeroline=False, rangeslider_visible=False,
        rangebreaks=_compute_rangebreaks(history, interval),
        showspikes=True, spikemode="across", spikesnap="cursor",
        spikecolor=SPIKE_COLOR, spikethickness=1, spikedash=SPIKE_DASH,
    )
    if visible_range is not None:
        fig.update_xaxes(range=list(visible_range))
    # Locking the y-axis (price/volume scale) means scrolling or dragging
    # on the chart only ever moves through time - it can never distort
    # the price scale, which is what makes trackpad scroll-to-zoom feel
    # like "see more/fewer days" instead of "zoom in/out on everything."
    fig.update_yaxes(
        gridcolor=GRIDLINE_COLOR, showgrid=True, zeroline=False, fixedrange=True,
        showspikes=True, spikemode="across", spikesnap="cursor",
        spikecolor=SPIKE_COLOR, spikethickness=1, spikedash=SPIKE_DASH,
        side="right",
    )
    fig.update_yaxes(title_text="Volume", row=2, col=1)
    if has_overlay:
        # Overrides the generic styling just above for this one axis -
        # on the left (opposite the primary scale) and without its own
        # gridlines, so it doesn't compete with the primary axis's grid
        # for the same horizontal lines. Colored to match its line/badge
        # so it reads as "belonging" to that ticker at a glance.
        fig.update_yaxes(
            side="left", showgrid=False, zeroline=False, fixedrange=True,
            title_text=settings["overlay_symbol"],
            title_font=dict(color=settings["overlay_color"]),
            tickfont=dict(color=settings["overlay_color"]),
            row=1, col=1, secondary_y=True,
        )
    else:
        # make_subplots() above always reserves this secondary axis (so
        # the SAME figure layout works whether or not an overlay ends up
        # attached to it) - without hiding it here, an unused empty axis
        # would otherwise still render on the right, right on top of the
        # real price axis, whenever there's no overlay ticker.
        fig.update_yaxes(visible=False, row=1, col=1, secondary_y=True)

    # No floating tooltip box over the chart for candles/MAs/volume -
    # the crosshair plus the live summary line above the chart replace
    # it. "none" (rather than "skip") still fires the hover EVENTS that
    # summary line depends on; it only hides Plotly's own popup label.
    #
    # Entry/exit markers are the one exception, left alone here on
    # purpose: showing what a marker IS used to mean appending a second
    # line to that summary line instead, which changed its height every
    # time the crosshair crossed a marker - the whole chart visibly
    # jumped up and down below it. Plotly's own floating tooltip doesn't
    # have that problem (it's an overlay, not part of the page layout),
    # and it already appears anchored right next to the marker itself,
    # which happens to sit in the low band near the volume panel - so
    # this is what actually satisfies "show it near the arrow" instead
    # of "show it in a fixed bar that has to grow to fit it."
    for trace in fig.data:
        if trace.meta == "entry_exit_marker":
            trace.hoverlabel = dict(
                bgcolor=CHART_BACKGROUND, bordercolor=outcome_color, font=dict(color=CHART_TEXT_COLOR, size=11))
            continue
        trace.hovertemplate = None
        trace.hoverinfo = "none"

    return fig, fit_payload


def _chart_signature(fig):
    """
    A stable fingerprint of a figure's DATA - everything except its
    drawn shapes (line/rect annotations - see build_figure()'s
    `drawings` parameter). render_interactive_chart() below uses this
    to tell the chart component "this is still fundamentally the same
    chart" versus "this is a genuinely different chart now" (a new
    symbol, timeframe, or Chart Settings change).

    That distinction matters because saving a drawing triggers a normal
    Streamlit rerun (like any widget), which re-invokes the component
    with fresh args - without this signature, the component couldn't
    tell that apart from an actual chart change, and would rebuild the
    whole chart on every single drawing edit, resetting your current
    pan/zoom position and selected tool every time.
    """
    fig_dict = fig.to_dict()
    fig_dict["layout"] = {k: v for k, v in fig_dict["layout"].items() if k != "shapes"}
    return hashlib.md5(json.dumps(fig_dict, sort_keys=True, default=str).encode()).hexdigest()


def _json_safe(value):
    """
    Recursively replaces NaN/Infinity floats with None, so json.dumps()
    of the result is valid, spec-compliant JSON. Python's json module
    happily emits a literal `NaN`/`Infinity` token for these by default
    - not valid JSON by the actual spec, and the browser's strict
    JSON.parse() rejects it outright the moment it appears anywhere in
    the string. That used to mean one bad/incomplete data point
    anywhere in fit_payload (e.g. a stray NaN high/low from yfinance)
    silently broke the ENTIRE chart component - the render event's own
    JSON.parse(args.fit_json) call would throw before initChart() ever
    ran, leaving a blank area with no visible error anywhere in the
    Streamlit app itself (only in the browser console). The chart
    component's own JS (see chart_component/index.html's
    seriesExtent()) already treats null as "no data for this point" -
    it just needs valid JSON to get that far. Plotly's own fig.to_json()
    already does the equivalent conversion for the figure itself; this
    covers fit_payload, which is serialized with plain json.dumps().
    """
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def render_interactive_chart(fig, fit_payload, drawings, key):
    """
    Renders the chart via the trading_journal_chart custom component
    (see chart_component/index.html and this module's own
    _chart_component declaration up top) - a real bidirectional
    Streamlit component, not a plain st.iframe embed, since drawing
    tools (and the current pan/zoom position - see below) need to send
    data back to Python, which a plain iframe has no way to do.

    `drawings` is this symbol's current saved shapes (see
    database.get_drawings()) - baked into the chart on load via
    build_figure()'s own `drawings` parameter, and editable from there
    (move/resize/erase existing ones, or add new).

    Returns {"drawings": [...], "view_range": (start, end) datetimes or
    None}. `drawings` reflects whatever's on the chart right now; it's
    the CALLER's job to compare that against what's saved and call
    database.save_drawings() if it's different - this function only
    renders and reports, it doesn't decide when to persist anything.
    `view_range` is the chart's current x-axis range (None until the
    component's first report arrives, or if the user hasn't panned/
    zoomed) - lets a caller capture "whatever's on screen right now"
    (see pages/1_Trade_Analyzer.py's Review Session "Save this
    timeframe") instead of always re-deriving a fresh default view.
    Parsed here (the raw values from the browser are date strings,
    not always the same format Python's own datetime.fromisoformat()
    can parse pre-3.11) so every caller gets plain datetimes, not one
    more string format to handle itself.

    `key` must be unique per chart on the page, same rules as any other
    Streamlit widget key.
    """
    result = _chart_component(
        fig_json=fig.to_json(),
        fit_json=json.dumps(_json_safe(fit_payload)),
        drawings=drawings,
        chart_signature=_chart_signature(fig),
        colors=_component_theme_colors(),
        key=key,
        default={"drawings": drawings, "view_range": None},
    )
    raw_range = result.get("view_range")
    view_range = (
        (pd.Timestamp(raw_range[0]).to_pydatetime(), pd.Timestamp(raw_range[1]).to_pydatetime())
        if raw_range else None
    )
    return {"drawings": result.get("drawings", []), "view_range": view_range}
