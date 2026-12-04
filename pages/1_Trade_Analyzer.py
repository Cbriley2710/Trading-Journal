"""
Trade Analyzer
=====================
Pick one of your past completed trades and see its ticker on a price
chart, with the entry (buy) and exit (sell) marked - so you can look
back at what the stock was actually doing around a trade, not just the
numbers in the tracker.

Price history comes from `yfinance` - a free library that pulls
historical prices from Yahoo Finance, no account or API key needed.
It's an unofficial wrapper around Yahoo's own data (not a paid,
guaranteed-uptime service), which is fine for personal use but means a
symbol occasionally has gaps or fails to return data - handled below
with a plain message rather than a crash.

The actual chart-building (candlesticks, moving averages, colors,
ticker overlay) lives in charting.py, shared with the Shortlist page
and the Daily Report - this file just wires up trade
selection and the fact tiles around it.

Also here: the guided Review Session (see render_review_session()
below) - the same "step through a queue, write a note, Save & Next"
idea as Shortlist's Journal Session, but for CLOSED trades picked from
a date range instead of today's open positions/watchlist. A review can
also capture chart snapshots at more than one timeframe per trade (see
"Save this timeframe" below) - useful when something notable shows up
on, say, the hourly chart but not the daily one. Saved reviews are
browsed in the "Past Review Reports" expander on this same page (see
review_browser.py).

This is a second "page" of the dashboard app - Streamlit automatically
turns any file placed in a pages/ folder next to dashboard.py into its
own page, listed in the sidebar. Nothing needs to be registered by
hand.
"""

from datetime import timedelta

import pandas as pd
import streamlit as st

import auth
import charting
import database
import nav
import review_browser
import session_keys as sk
import twitter_post
import ui
from analyze_trades import is_trade_journaled, review_session_stats, review_session_summary, trade_label, trade_stats

st.set_page_config(page_title="Trade Analyzer", page_icon="📈", layout="wide", initial_sidebar_state="collapsed")

if not auth.check_password():
    st.stop()

nav.render_top_nav("trade_analyzer")

st.title("Trade Analyzer")

# The buckets a reviewed trade can be tagged with (see render_review_session()
# below) - a fixed list rather than free-text so the PDF can filter
# and count by bucket later without having to parse free-form tag text. A
# trade can have more than one (e.g. "Emotional Buy/Sell" AND "Panic Sell"),
# so this backs a multiselect, not a single choice - stored as a plain list
# of strings in trade_reviews.tags (see database.save_trade_review()).
TRADE_REVIEW_TAGS = [
    "Should have never taken", "Good trade", "Great trade", "Too extended",
    "Market not in the right space", "Got shook and should have never sold",
    "Emotional buy/sell", "Failed but would take again", "Poor volume",
    "Good volume", "Model book", "Follow up buy", "No setup",
    "Well defined setup", "Panic sell", "DUMB AF", "FUCKN IDIOT",
    "Forcing trades",
]


def load_trades():
    conn = database.get_connection()
    return database.get_trades(conn, nav.selected_account())


def fact_tile(column, label, value, color=None):
    """This page's stat tile - same default size as every other page's
    now (see ui.stat_tile()'s own docstring; this used to be a smaller
    1.3rem here and on Shortlist only, a leftover inconsistency from
    before this shared helper existed)."""
    ui.stat_tile(column, label, value, color)


def render_trade_facts(conn, trade):
    """The fact tiles (entry/exit, P/L, % change, days held, entry % of
    account, equity contribution) for one closed trade - shared by the
    plain single-trade view and each step of the Review Session below.
    The actual numbers come from analyze_trades.trade_stats(), so the
    PDF display of the same trade always agrees with what's
    shown here. Entry % of Account and Equity Contribution are both
    left off entirely (not shown as blank/zero tiles) if the Jan 1
    account value baseline hasn't been set yet on the Settings page -
    see trade_stats()'s own docstring for why there's nothing
    meaningful to divide by without it."""
    stats = trade_stats(
        trade["direction"], trade["buy_price"], trade["sell_price"], trade["quantity"],
        trade["profit_loss"], trade["entry_date"].date(), trade["date"].date(),
        account_value=database.get_account_value(conn, database.account_for_trade(trade)),
    )
    outcome_color = charting.win_loss_color(trade["profit_loss"] >= 0)

    show_account_stats = stats["equity_contribution"] is not None
    cols = st.columns(7 if show_account_stats else 5)
    fact_tile(cols[0], "Short Entry" if stats["is_short"] else "Entry", f"${stats['entry_price']:,.2f}")
    fact_tile(cols[1], "Cover" if stats["is_short"] else "Exit", f"${stats['exit_price']:,.2f}")
    fact_tile(cols[2], "P/L", f"${trade['profit_loss']:,.2f}", outcome_color)
    fact_tile(cols[3], "% Change", f"{stats['pct_change']:,.2f}%", outcome_color)
    fact_tile(cols[4], "Days Held", f"{stats['days_held']:,.0f}")
    if show_account_stats:
        fact_tile(cols[5], "Entry % of Account", f"{stats['pct_of_account']:,.2f}%")
        fact_tile(cols[6], "Equity Contribution", f"{stats['equity_contribution']:,.2f}%", outcome_color)


def render_trade_chart(conn, trade, key_prefix, anchor_id=None, timeframe_label=None, exits=None, fills=None):
    """
    The Chart-Settings controls plus the interactive price chart for one
    closed trade - extracted from what used to be this page's own
    inline, one-shot code so the Review Session below can render several
    different trades (and re-render the SAME trade at a freshly picked
    timeframe) within one script run, the same reason Shortlist's
    render_price_chart() exists as a real function instead of inline
    page code.

    `exits`, if given, is a list of {"date", "price", "quantity"} dicts -
    see charting.build_figure()'s own docstring on entry_point["exits"].
    Only the Review Session passes this, for a `trade` that's really a
    buy lot's blended stand-in (see _combine_trade_group()) - the plain
    single-trade view below never has more than one real exit to show.

    `fills`, if given, switches this into the per-ticker OVERVIEW chart
    (see render_ticker_overview()): instead of one trade's own entry/exit
    markers, every buy/sell in the list is drawn as its own arrow - see
    charting.build_figure()'s `fills` parameter. `trade` is then just a
    stand-in whose entry_date/date span the first to the last fill.

    `timeframe_label`, if given, skips rendering the Timeframe radio
    here entirely and fetches/shows that timeframe instead - the Review
    Session renders its OWN Timeframe control further down the page
    (see render_review_session()), alongside Save & Next/Skip, instead
    of above the chart here. Leave it None (the default) to render the
    radio in its usual spot right above the chart, which the plain
    single-trade view below still does.

    Returns (timeframe_label, settings, chart_rendered, view_range) -
    the caller needs `timeframe_label`/`settings` to capture a matching
    snapshot via charting.build_trade_review_snapshot() when "Save this
    timeframe" is clicked, `chart_rendered` (False when there's no
    price data) to know whether to skip straight past the review
    controls instead of showing them against a chart that isn't there,
    and `view_range` (see charting.render_interactive_chart()) so that
    same snapshot can match wherever the chart's actually been panned/
    zoomed to instead of always resetting to the default view.
    """
    if timeframe_label is None:
        timeframe_options = list(charting.TIMEFRAMES.keys())
        timeframe_label = st.radio(
            "Timeframe", options=timeframe_options, index=timeframe_options.index("Daily"),
            horizontal=True, key=f"{key_prefix}_timeframe")
    interval, padding_days = charting.TIMEFRAMES[timeframe_label]
    if fills:
        # The overview already spans first fill to last fill, so it only
        # needs a little breathing room either side, not a full
        # single-trade window.
        padding_days = max(1, padding_days // 4)

    control_cols = st.columns([4, 1])
    settings = charting.render_settings_toolbar(control_cols[1], key_prefix)
    control_cols[0].caption("Scroll on the chart to zoom in/out through time; drag or swipe to pan.")

    # The chart opens showing just this default window (visible_start
    # to visible_end), but fetches a much wider one (wide_start to
    # wide_end - see FETCH_BUFFER_MULTIPLIER) so scrolling/zooming out
    # on the chart reveals real history instead of hitting an empty
    # edge immediately.
    visible_start = trade["entry_date"] - timedelta(days=padding_days)
    # + right_margin_timedelta() so the last real candle doesn't sit
    # jammed against the right edge of the chart - see its own docstring.
    visible_end = trade["date"] + timedelta(days=padding_days) + charting.right_margin_timedelta(interval)

    fetch_padding_days = padding_days * charting.FETCH_BUFFER_MULTIPLIER
    wide_start = trade["entry_date"] - timedelta(days=fetch_padding_days)
    wide_end = trade["date"] + timedelta(days=fetch_padding_days)

    # Fetch extra history before wide_start so the longest selected
    # moving average already has a real window of data at the left edge
    # of the fetched range, instead of only "warming up" partway
    # through it.
    max_ma_period = max(settings["ma_periods"], default=0)
    lookback_days = max_ma_period * charting.LOOKBACK_DAYS_PER_PERIOD[interval]
    fetch_start = wide_start - timedelta(days=lookback_days)

    with st.spinner(f"Fetching {timeframe_label.lower()} price history for {trade['symbol']}..."):
        history = charting.fetch_history(
            trade["symbol"], fetch_start, wide_start, wide_end, interval, settings["ma_periods"], settings["ma_type"])

    if history.empty:
        st.warning(charting.history_error_message(history, trade["symbol"]))
        return timeframe_label, settings, False, None

    overlay_history = None
    if settings["overlay_symbol"]:
        with st.spinner(f"Fetching overlay data for {settings['overlay_symbol']}..."):
            overlay_history = charting.fetch_history(
                settings["overlay_symbol"], fetch_start, wide_start, wide_end, interval, [])
        if overlay_history.empty:
            st.warning(
                charting.history_error_message(overlay_history, settings["overlay_symbol"])
                + " Showing chart without it."
            )
            overlay_history = None

    entry_point = {
        "entry_date": trade["entry_date"], "buy_price": trade["buy_price"],
        "exit_date": trade["date"], "sell_price": trade["sell_price"],
        "direction": trade["direction"],
    }
    if fills:
        # No exit means no entry->exit line, and entry_label="Added"
        # means no entry marker either - the arrows ARE the markers here.
        entry_point = {"entry_date": trade["entry_date"], "buy_price": trade["buy_price"]}
    if exits:
        entry_point["exits"] = exits

    # The overview chart (`fills`) shows no saved drawings and saves none:
    # a ticker's saved drawings include leftover automatic buy/sell
    # guide lines (thin lines running out to the price axis) that would
    # clutter the arrows, and since drawings are saved per ticker as one
    # list, saving from a chart that didn't load them would overwrite
    # the ones you drew on this ticker's other charts.
    saved_drawings = [] if fills else database.get_drawings(conn, trade["symbol"])

    if anchor_id:
        st.markdown(f'<div id="{anchor_id}"></div>', unsafe_allow_html=True)

    fig, fit_payload = charting.build_figure(
        trade["symbol"], history, entry_point, settings, overlay_history, interval=interval,
        visible_range=(visible_start, visible_end), drawings=saved_drawings, bake_arrow_traces=False,
        show_earnings_markers=True, entry_label="Added" if fills else "Entry", fills=fills)
    chart_result = charting.render_interactive_chart(fig, fit_payload, saved_drawings, key=key_prefix)
    current_drawings = chart_result["drawings"]

    # Only writes to the database when something's actually different
    # from what's saved - see pages/2_Shortlist.py's own
    # render_price_chart() for the same pattern.
    if current_drawings != saved_drawings and not fills:
        database.save_drawings(conn, trade["symbol"], current_drawings)

    return timeframe_label, settings, True, chart_result["view_range"]


# --- Review Session ---------------------------------------------------

def _trade_key(trade):
    """The natural-key tuple that identifies one closed trade -
    symbol/entry_date/exit_date/direction/quantity/buy_price/sell_price,
    all as plain values so it's usable as both a dict key and a
    JSON-safe persisted value. NOT trades.id - see trade_reviews' own
    schema comment in database.py for why a trade's id isn't a stable
    identifier across an import (database.rebuild_trades() regenerates
    it from scratch every time).

    Includes quantity/buy_price/sell_price, not just symbol/dates/
    direction - LIFO matching can legitimately produce two SEPARATE
    closed trades for the same symbol with the identical entry AND
    exit date (e.g. a sell that filled in two separate executions the
    same day, matched against the same buy lot) - confirmed for real
    against production data (two DOCN trades, both 06/01 to 06/05
    LONG, one for 210 shares at $169.51, the other for 2 shares at
    $169.75). Without these extra fields, both collided onto the same
    key and crashed the selection checklist with a duplicate widget
    key. These fields are exactly what rebuild_trades() recomputes
    identically from the same transaction history, so this stays valid
    across an import the same way symbol/dates/direction already do.
    """
    return (
        trade["symbol"], trade["entry_date"].date().isoformat(), trade["date"].date().isoformat(),
        trade["direction"], trade["quantity"], trade["buy_price"], trade["sell_price"],
    )


def _lot_key(trade):
    """The buy-lot key - symbol/direction/entry date/entry price - used
    to group trades for review (see _group_trades_into_lots() below).
    Deliberately narrower than _trade_key(): one buy can be exited
    across several SELL transactions on different days (a partial sell,
    then another partial sell later), and match_trades_lifo() produces
    one separate `trades` row per sell - same entry date/price every
    time, different exit date/price/quantity each. Rounding buy_price
    guards against float noise, though in practice every row sharing a
    lot carries the exact same stored value (it traces back to the same
    literal BUY transaction)."""
    return (trade["symbol"], trade["direction"], trade["entry_date"].date().isoformat(), round(trade["buy_price"], 6))


def _group_trades_into_lots(trades):
    """
    Groups closed trades that share the same buy lot together - see
    _lot_key() above for what "same lot" means. A trade whose lot has
    no other member in `trades` comes back as its own one-item group,
    so every caller can treat the result uniformly (a list of groups,
    never a mix of bare trades and groups).

    Group order follows each group's FIRST member's position in
    `trades` - callers pass an already-sorted list (see
    render_review_selection()'s oldest-first sort), and grouping here
    must not silently re-sort it.

    This is a REVIEW-SESSION-ONLY grouping: it only changes how many
    steps the guided walkthrough has and what's shown together on each
    one. It does NOT change database.get_trades() or anything that
    reads it - win rate, total P/L, the Excel tracker, and Dashboard
    stats all keep counting each sell as its own separately-realized
    trade, which is the financially accurate shape. See
    _combine_trade_group() for how a group's members get blended into
    one thing to DISPLAY, and render_review_session()'s save step for
    how one review ends up saved against every member individually.
    """
    groups_by_key = {}
    order = []
    for t in trades:
        key = _lot_key(t)
        if key not in groups_by_key:
            groups_by_key[key] = []
            order.append(key)
        groups_by_key[key].append(t)
    return [groups_by_key[key] for key in order]


def _combine_trade_group(members):
    """
    Builds a single DISPLAY-ONLY trade dict representing a whole group
    from _group_trades_into_lots() - entry date/price are shared by
    every member already, exit date is the LATEST one (when the lot was
    actually fully closed), exit price is the quantity-weighted average
    across every sell, and quantity/profit_loss are totals. Fed into
    trade_label()/trade_stats()/render_trade_facts()/render_trade_chart()
    exactly like a real trade dict, which never need to know a group was
    involved at all.

    For a one-member group (the ordinary, non-split case) this just
    returns that member as-is - no blending math, no risk of float
    drift from a pointless single-item "average".
    """
    if len(members) == 1:
        return members[0]
    total_quantity = sum(m["quantity"] for m in members)
    last_exit = max(members, key=lambda m: m["date"])
    return {
        "symbol": members[0]["symbol"], "direction": members[0]["direction"],
        "entry_date": members[0]["entry_date"], "buy_price": members[0]["buy_price"],
        "quantity": total_quantity, "date": last_exit["date"],
        "sell_price": sum(m["sell_price"] * m["quantity"] for m in members) / total_quantity,
        "profit_loss": sum(m["profit_loss"] for m in members),
    }


def _queue_natural_keys(queue):
    """The plain natural-key list that gets persisted for resuming - one
    entry per queue STEP, each itself a list of that step's member(s)'
    natural-key dicts (almost always just one; more than one for a
    grouped buy lot - see _group_trades_into_lots()). See
    trade_review_session_progress's own schema comment in database.py
    for why the full trade dicts (datetimes, floats) aren't stored
    as-is."""
    return [[_natural_key_dict(member) for member in group] for group in queue]


def _natural_key_dict(trade):
    """One trade's natural key as a JSON-safe dict - see _trade_key()."""
    s, e, x, d, q, b, sp = _trade_key(trade)
    return {"symbol": s, "entry_date": e, "exit_date": x, "direction": d, "quantity": q, "buy_price": b, "sell_price": sp}


def _saved_key_tuple(s):
    """The comparable tuple form of one saved natural-key dict (from
    _natural_key_dict()) - shared by _reorder_for_resume() below."""
    return (s["symbol"], s["entry_date"], s["exit_date"], s["direction"], s["quantity"], s["buy_price"], s["sell_price"])


def _reorder_for_resume(trades, saved_order):
    """Filters/reorders TODAY's real closed trades to match
    `saved_order` (the queue-of-groups saved when a paused Review
    Session was started - see _queue_natural_keys()), rebuilding each
    step as a list of trade dicts. A step with ANY member no longer
    matching today's real trades (its underlying transactions were
    edited/re-imported since) is dropped ENTIRELY, not just that one
    member - resuming a partial, different-shaped version of a lot that
    was reviewed together would be more confusing than just dropping it,
    same spirit as Journal Session's own _reorder_for_resume() in
    pages/2_Shortlist.py.

    Also tolerates the OLD, pre-grouping queue shape - a flat list of
    bare natural-key dicts instead of a list of per-step GROUPS - so a
    Review Session already in progress when trade grouping shipped
    resumes fine (ungrouped, one trade per step) instead of crashing
    the next time the app restarts and tries to read it (a real
    incident: `for s in group` over a bare dict iterates its KEYS, not
    natural-key dicts, so _saved_key_tuple(s) blew up on the first
    string key it saw)."""
    by_key = {_trade_key(t): t for t in trades}
    result = []
    for group in saved_order:
        if isinstance(group, dict):
            group = [group]
        members = [by_key[_saved_key_tuple(s)] for s in group if _saved_key_tuple(s) in by_key]
        if len(members) == len(group):
            result.append(members)
    return result


def _fills_from_trades(trades):
    """
    Turns closed trades into the individual buys and sells they came
    from, in the shape charting.build_figure()'s `fills` wants. A LONG
    trade is bought at its entry and sold at its exit; a SHORT is the
    reverse (sold first, bought back to cover). Several trades that share
    one real order - like a 450-share buy that LIFO matching split into
    a 200-share and a 250-share trade - produce identical entries here,
    and the chart adds those back together into one arrow.
    """
    fills = []
    for trade in trades:
        is_short = trade["direction"] == "SHORT"
        # buy_price/sell_price keep their names for shorts too (see
        # match_trades_lifo()): the entry is the short SALE, the exit the cover.
        entry_side, entry_price = ("sell", trade["sell_price"]) if is_short else ("buy", trade["buy_price"])
        exit_side, exit_price = ("buy", trade["buy_price"]) if is_short else ("sell", trade["sell_price"])
        fills.append({"date": trade["entry_date"], "side": entry_side, "quantity": trade["quantity"], "price": entry_price})
        fills.append({"date": trade["date"], "side": exit_side, "quantity": trade["quantity"], "price": exit_price})
    return fills


def _tickers_with_several_trades(queue):
    """{symbol: [every closed trade in the session]} for each ticker that
    has 2 or more review STEPS in this session's queue - the tickers worth
    an all-trades overview chart. (A single buy exited across several
    sells is ONE step, so it doesn't count as "several trades" by itself.)"""
    steps_per_symbol = {}
    for group in queue:
        steps_per_symbol.setdefault(group[0]["symbol"], []).append(group)
    return {
        symbol: [member for group in groups for member in group]
        for symbol, groups in steps_per_symbol.items() if len(groups) >= 2
    }


def render_ticker_overview(conn, symbol, trades):
    """One ticker's overview chart: every buy and sell from `trades` as
    green (buy) / red (sell) arrows on a single price chart. Reuses
    render_trade_chart() - same timeframe picker, Chart Settings and
    drawing tools as any other chart - by handing it a stand-in "trade"
    that spans the first fill to the last one. Returns (fills, chart_info)
    - what a tweet of this chart needs (see _render_ticker_overview_step())."""
    fills = _fills_from_trades(trades)
    first_date = min(f["date"] for f in fills)
    last_date = max(f["date"] for f in fills)
    stand_in = {
        "symbol": symbol, "entry_date": first_date, "date": last_date,
        "buy_price": fills[0]["price"], "sell_price": None, "direction": "LONG",
    }
    chart_info = render_trade_chart(conn, stand_in, key_prefix=f"overview_{symbol}", fills=fills)
    return fills, chart_info  # chart_info: (timeframe_label, settings, chart_rendered, view_range)


def _render_ticker_overview_step(conn, session, symbol, trades, index, queue_length):
    """
    The stop shown right BEFORE the first trade of a ticker that has
    several trades in this session: one chart with all of that ticker's
    trades on it (green buy / red sell arrows), then each trade gets its
    own normal review as the queue reaches it, in the queue's usual
    oldest-first order. Notes written here are saved with the report
    (see database.save_review_overview_notes()). The ticker is
    remembered in the session as "seen" so navigating back to this
    trade doesn't show this stop a second time.
    """
    st.subheader(f"Overview: all {len(trades)} {symbol} trades in this review")
    st.caption(
        "Green arrows are buys, red arrows are sells - hover an arrow for the date and shares. "
        f"Every {symbol} trade still gets its own review as it comes up (next: trade {index + 1} "
        f"of {queue_length}).")
    st.progress(index / queue_length)
    fills, (timeframe_label, settings, chart_rendered, view_range) = render_ticker_overview(conn, symbol, trades)

    # Notes on the overall picture for this ticker, saved with the report
    # (shown in Past Review Reports and the PDF). Pre-filled if you've
    # already written some, e.g. after navigating back to this stop.
    saved_notes = database.get_review_overview_notes(conn, session["report_id"]).get(symbol, "")
    with st.form(key=f"review_overview_form_{symbol}", border=False):
        notes = st.text_area(
            f"{symbol} Overview Notes", value=saved_notes, height=120,
            placeholder=f"How did you manage {symbol} across these trades as a whole?",
            key=f"review_overview_notes_{symbol}",
        )
        post_to_x = st.checkbox(
            "Tweet", key=f"review_overview_post_to_x_{symbol}",
            help="Post this overview chart + these notes to X after saving")
        if st.form_submit_button(f"Save & Continue to the first {symbol} trade →", type="primary"):
            database.save_review_overview_notes(conn, session["report_id"], symbol, notes)
            session.setdefault("overviews_seen", []).append(symbol)
            st.session_state[sk.SCROLL_TO_REVIEW_ANCHOR] = True
            if post_to_x:
                # Same read-only Post/Cancel preview the per-trade Tweet
                # checkbox uses. "overview" tells the handler at the
                # bottom of this file NOT to advance to the next trade
                # when it resolves - it just returns to this ticker's
                # first trade (the overview is already marked seen above).
                image = None
                if chart_rendered:
                    with st.spinner("Building the overview image..."):
                        image = charting.build_ticker_overview_snapshot(
                            symbol, fills, timeframe_label, settings, view_range_override=view_range)
                if image is not None:
                    st.session_state[sk.PENDING_TWEET] = {
                        "symbol": symbol, "image": image, "caption": twitter_post.build_caption(notes, symbol),
                        "session_key": sk.REVIEW_SESSION, "overview": True,
                    }
                else:
                    st.toast("No chart available to tweet - notes saved, skipping the tweet.", icon="⚠️")
            st.rerun()


def _jump_review_session(conn, session, new_index):
    """Moves the Review Session directly to `new_index` - used by the
    Previous button and the trade-jump dropdown below. Same "clear this
    trade's scratch snapshot state, persist, scroll+focus on arrival,
    rerun" as _advance_review_session() below, just to an arbitrary
    index instead of always the next one."""
    session["index"] = new_index
    session["pending_snapshots"] = {}
    database.save_review_session_progress(
        conn, session["report_id"], _queue_natural_keys(session["queue"]), session["index"])
    st.session_state[sk.SCROLL_TO_REVIEW_ANCHOR] = True
    st.rerun()


def _advance_review_session(conn, session):
    """Moves the Review Session to the next trade: bumps the index,
    clears any snapshots captured for the trade just finished, persists
    the new progress, flags the next render to scroll back down and
    focus the notes box, and reruns. Shared by Save & Next and Skip."""
    session["index"] += 1
    session["pending_snapshots"] = {}
    database.save_review_session_progress(
        conn, session["report_id"], _queue_natural_keys(session["queue"]), session["index"])
    st.session_state[sk.SCROLL_TO_REVIEW_ANCHOR] = True
    st.rerun()


def _render_review_intro(conn, session):
    """The Review Session's opening journal entry, shown once before
    the first trade - "predictions_notes" being NULL is what signals
    this hasn't been written yet (see database.get_review_report()),
    so resuming an in-progress session never asks again."""
    _render_previous_review(conn, session["report_id"])
    st.subheader("Before You Begin")
    with st.form(key="review_intro_form", clear_on_submit=True, border=False):
        notes = st.text_area(
            "How do you feel about the upcoming review session, and what are your predictions?",
            height=100, key="review_intro_notes",
        )
        if st.form_submit_button("Continue →", type="primary"):
            database.save_review_predictions_notes(conn, session["report_id"], notes)
            st.rerun()


def _render_previous_review(conn, current_report_id):
    """
    Shown above the opening journal box: how the PREVIOUS Review Session
    went - what you wrote before you began (your goals/predictions), its
    Session Summary numbers, and your closing reflections - so this
    session starts from what you said last time. "Previous" is the most
    recent other report that actually has reviewed trades; nothing is
    shown if there isn't one yet.
    """
    previous = next(
        (r for r in database.get_review_reports(conn) if r["id"] != current_report_id and r["trade_count"] > 0),
        None)
    if previous is None:
        return
    report = database.get_review_report(conn, previous["id"])
    if report["range_start"] and report["range_end"]:
        range_text = f"{report['range_start']:%m/%d/%Y} to {report['range_end']:%m/%d/%Y}"
    else:
        range_text = "all trades"
    st.subheader(f"Your Last Review Session - {report['created_at']:%B %d, %Y}")
    st.caption(f"Trades closed {range_text} - {len(report['reviews'])} reviewed.")

    st.markdown("**What you wrote before you began**")
    st.write(report["predictions_notes"] or "_Nothing written._")

    _render_review_summary(report["reviews"])

    st.markdown("**Your reflections afterward**")
    st.write(report["reflections_notes"] or "_No reflections were written for that session._")
    st.divider()


def _render_review_summary(reviews, caption=None):
    """Renders analyze_trades.review_session_summary()'s numbers -
    shown once, on the Reflections screen, so the session's closing
    journal entry can actually be written with the real numbers in
    view instead of from memory. Also rendered (as PDF text) on the
    emailed report's own Reflections page - see trade_review_report.py."""
    summary = review_session_summary(reviews)
    if summary is None:
        return
    st.subheader("Session Summary")
    if caption:
        st.caption(caption)

    win_color = charting.win_loss_color(True)
    loss_color = charting.win_loss_color(False)

    top_cols = st.columns(4)
    ui.stat_tile(top_cols[0], "Batting Average", f"{summary['batting_avg']:.1f}%")
    ui.stat_tile(
        top_cols[1], "Total P/L", f"${summary['total_pl']:,.2f}",
        win_color if summary["total_pl"] >= 0 else loss_color)
    ui.stat_tile(top_cols[2], "Wins", f"{summary['win_count']}", win_color)
    ui.stat_tile(top_cols[3], "Losses", f"{summary['loss_count']}", loss_color)

    bottom_cols = st.columns(4)
    ui.stat_tile(
        bottom_cols[0], "Avg Win $",
        f"${summary['avg_win_dollar']:,.2f}" if summary["avg_win_dollar"] is not None else "—", win_color)
    ui.stat_tile(
        bottom_cols[1], "Avg Loss $",
        f"${summary['avg_loss_dollar']:,.2f}" if summary["avg_loss_dollar"] is not None else "—", loss_color)
    ui.stat_tile(
        bottom_cols[2], "Avg Win %",
        f"{summary['avg_win_pct']:,.2f}%" if summary["avg_win_pct"] is not None else "—", win_color)
    ui.stat_tile(
        bottom_cols[3], "Avg Loss %",
        f"{summary['avg_loss_pct']:,.2f}%" if summary["avg_loss_pct"] is not None else "—", loss_color)

    st.caption(
        "Win $/Loss $ totals: "
        + (f"${summary['total_win_dollar']:,.2f} won" if summary["total_win_dollar"] is not None else "no wins")
        + "  ·  "
        + (f"${summary['total_loss_dollar']:,.2f} lost" if summary["total_loss_dollar"] is not None else "no losses")
    )

    per_ticker_rows = sorted(
        (
            {
                "Symbol": symbol, "Trades": row["trades"], "Wins": row["wins"],
                "Losses": row["trades"] - row["wins"],
                "Win Rate": f"{row['wins'] / row['trades'] * 100:.0f}%",
                "Net P/L": row["net_pl"],
            }
            for symbol, row in summary["per_ticker"].items()
        ),
        key=lambda row: row["Net P/L"], reverse=True,
    )
    st.dataframe(
        per_ticker_rows, hide_index=True, width="stretch",
        column_config={"Net P/L": st.column_config.NumberColumn(format="$%.2f")},
    )
    st.divider()


# The rows of the rolling stats table: (label, review_session_stats() key,
# how to format a value, whether to color it green/red by sign).
_ROLLING_STAT_ROWS = [
    ("Trades Reviewed", "trades", "{:,.0f}", False),
    ("Batting Average", "batting_avg", "{:.1f}%", False),
    ("Total P/L", "total_pl", "{:+,.2f}", True),
    ("Equity Gain/Loss (% of account)", "equity_change_pct", "{:+,.2f}%", True),
    ("Avg Starting Position (% of account)", "avg_position_pct", "{:,.2f}%", False),
    ("Avg Win $", "avg_win_dollar", "{:+,.2f}", True),
    ("Avg Loss $", "avg_loss_dollar", "{:+,.2f}", True),
    ("Avg Win %", "avg_win_pct", "{:+,.2f}%", True),
    ("Avg Loss %", "avg_loss_pct", "{:+,.2f}%", True),
    ("Largest Single Loss $", "largest_loss_dollar", "{:+,.2f}", True),
    ("Largest Single Loss (% of its account)", "largest_loss_pct", "{:+,.2f}%", True),
    ("Profit Factor (won / lost)", "profit_factor", "{:,.2f}", False),
    ("Expectancy (avg P/L per trade)", "expectancy", "{:+,.2f}", True),
    ("Avg Days Held - Winners", "avg_days_win", "{:,.1f}", False),
    ("Avg Days Held - Losers", "avg_days_loss", "{:,.1f}", False),
]


def _render_rolling_stats(conn, current_report_id, sessions=6):
    """
    The last `sessions` Review Sessions side by side (this one included),
    oldest on the left: each column is a session's trade date range,
    each row a stat from analyze_trades.review_session_stats() - so you
    can see whether win rate, position size, holding time and so on are
    drifting from one session to the next.

    A review doesn't record which brokerage account its trade was in, so
    each one is matched back to its trade (by the same natural key
    everything else uses) to find the account, and "% of account" divides
    by THAT account's Jan 1 balance (a trade in an account with no balance
    saved yet is left out of the position-size average). The equity
    gain/loss row divides each session's total P/L by the combined Jan 1
    balance of all your accounts. Until any account has its own balance,
    everything falls back to the single all-accounts figure.
    """
    reports = [r for r in database.get_review_reports(conn) if r["trade_count"] > 0][:sessions]
    if not reports:
        return
    reports = list(reversed(reports))  # oldest first, so reading left to right goes forward in time
    reviews_by_report = database.get_reviews_for_reports(conn, [r["id"] for r in reports])

    balance_for, portfolio_value = database.review_balance_lookup(conn)

    columns, stats_by_column = [], {}
    for report in reports:
        reviews = reviews_by_report.get(report["id"], [])
        stats = review_session_stats(reviews, [balance_for(r) for r in reviews], portfolio_value)
        if stats is None:
            continue
        if report["range_start"] and report["range_end"]:
            label = f"{report['range_start']:%m/%d/%y} - {report['range_end']:%m/%d/%y}"
        else:
            label = f"All trades ({report['created_at']:%m/%d/%y})"
        if report["id"] == current_report_id:
            label += " (this session)"
        while label in stats_by_column:  # two sessions over the same range
            label += f" #{report['id']}"
        columns.append(label)
        stats_by_column[label] = stats

    if not columns:
        return
    st.subheader(f"Last {len(columns)} Review Session(s)")
    st.caption(
        "Each column is a session's trade date range. Equity Gain/Loss is the session's total P/L over "
        "the combined Jan 1 balance of your accounts; Avg Starting Position uses each trade's own "
        "account balance (set on the Dashboard's Account Settings).")
    table = pd.DataFrame(
        {col: [stats_by_column[col][key] for _label, key, _fmt, _color in _ROLLING_STAT_ROWS] for col in columns},
        index=[label for label, _key, _fmt, _color in _ROLLING_STAT_ROWS], dtype=object)

    win_color, loss_color = charting.win_loss_color(True), charting.win_loss_color(False)

    def color_by_sign(value):
        if value is None or pd.isna(value):
            return ""
        return f"color: {win_color if value >= 0 else loss_color}; font-weight: 600"

    styled = table.style
    for label, _key, fmt, colored in _ROLLING_STAT_ROWS:
        row = pd.IndexSlice[[label], :]
        styled = styled.format(fmt, subset=row, na_rep="—")
        if colored:
            styled = styled.map(color_by_sign, subset=row)
    st.dataframe(styled, width="stretch")
    st.divider()


def _render_review_outro(conn, session, trade_count, reviews):
    """The Review Session's closing journal entry, shown once after the
    last trade (only when at least one trade was actually saved - see
    caller) - same NULL-means-not-written-yet signal as the intro
    above. `reviews` (report["reviews"]) drives the Session Summary
    shown just above the Reflections box - see _render_review_summary()."""
    _render_review_summary(reviews)
    _render_rolling_stats(conn, session["report_id"])
    st.subheader("Reflections")
    with st.form(key="review_outro_form", clear_on_submit=True, border=False):
        notes = st.text_area("Reflections", height=100, key="review_outro_notes")
        if st.form_submit_button("Finish →", type="primary"):
            database.save_review_reflections_notes(conn, session["report_id"], notes)
            st.rerun()


def render_review_session(conn):
    """
    The guided Review Session: walks through every checked trade one at
    a time, full-screen, so reviewing all of them in one sitting is
    click-write-Save & Next instead of hunting for the next trade to
    look at every time. Mirrors pages/2_Shortlist.py's
    render_journal_session() closely. Bookended by a one-time journal
    entry before the first trade and after the last (see
    _render_review_intro()/_render_review_outro() above).

    `session["queue"]` is a list of STEPS, not a list of bare trades -
    almost always one trade per step, but a single buy exited across
    several sell transactions on different days becomes one step with
    several members (see _group_trades_into_lots()), reviewed together
    with one combined chart/notes/tags instead of once per sell. See
    _combine_trade_group() for the blended display dict and the Save &
    Next handling below for how one review ends up saved against every
    member individually.
    """
    session = st.session_state[sk.REVIEW_SESSION]
    queue, index = session["queue"], session["index"]

    report = database.get_review_report(conn, session["report_id"])
    if report["predictions_notes"] is None:
        _render_review_intro(conn, session)
        return

    if index >= len(queue):
        trade_count = len(report["reviews"])
        if trade_count == 0:
            # Every trade in the queue was Skipped - nothing worth
            # keeping, so don't leave an empty report cluttering the
            # Past Review Reports list. No point asking for
            # Reflections on a session with nothing reviewed in it.
            database.clear_review_session_progress(conn)
            database.delete_review_report(conn, session["report_id"])
            st.info("Session ended - nothing was saved, so no report was kept.")
        elif report["reflections_notes"] is None:
            _render_review_outro(conn, session, trade_count, report["reviews"])
            return
        else:
            database.clear_review_session_progress(conn)
            st.success(
                f"Review complete - {trade_count} trade(s) saved. "
                "See 'Past Review Reports' below to browse or email it."
            )
        if st.button("Back to Trade Analyzer"):
            del st.session_state[sk.REVIEW_SESSION]
            st.rerun()
        return

    # A ticker with several trades in this session gets an all-trades
    # overview chart right before its FIRST trade (then its trades are
    # reviewed one by one as the oldest-first queue reaches them). Shown
    # only when we're actually standing on that first trade, haven't
    # already seen the overview this sitting, and haven't already saved
    # a review for that ticker (so resuming a half-finished session
    # doesn't repeat it).
    overviews = _tickers_with_several_trades(queue)
    symbol_here = queue[index][0]["symbol"]
    if symbol_here in overviews and symbol_here not in session.get("overviews_seen", []):
        first_index = next(i for i, group in enumerate(queue) if group[0]["symbol"] == symbol_here)
        already_reviewed = any(r["symbol"] == symbol_here for r in report["reviews"])
        if index == first_index and not already_reviewed:
            _render_ticker_overview_step(conn, session, symbol_here, overviews[symbol_here], index, len(queue))
            return

    # Almost always a single-item list - more than one when this step
    # is a buy lot exited across several sells on different days (see
    # _group_trades_into_lots()). `trade` is the blended stand-in used
    # for every display/chart/stats call below, exactly like a real
    # trade dict; `members` is what actually gets saved against.
    members = queue[index]
    trade = _combine_trade_group(members)
    # Every real exit event, for the chart to mark individually instead
    # of just the one blended average `trade["sell_price"]` works out to
    # - None (not a one-item list) for the ordinary non-grouped case, so
    # every chart call below falls back to its normal single-exit
    # marker with zero extra plumbing. See charting.build_figure()'s own
    # docstring on entry_point["exits"].
    exits = None
    if len(members) > 1:
        exits = [{"date": m["date"], "price": m["sell_price"], "quantity": m["quantity"]} for m in members]
    key_prefix = f"review_{index}"
    anchor_id = f"{key_prefix}_review_anchor"
    should_scroll = st.session_state.pop(sk.SCROLL_TO_REVIEW_ANCHOR, False)

    # Whatever's already saved for this step's trade(s) in THIS report,
    # if anything - non-None whenever the trade-jump dropdown or
    # Previous brought us back to one already reviewed earlier this
    # session (or a resumed one from a prior sitting). Checking just the
    # first member is enough: Save & Next below always writes the same
    # notes/tags/snapshots to EVERY member together, so either all of a
    # group's members have a saved review or none of them do. Drives
    # the notes prefill and the "already captured" snapshot caption
    # below, and tells Save & Next whether to update each member's row
    # instead of inserting a duplicate.
    existing_review = database.get_review_for_trade(conn, session["report_id"], members[0])

    # Which trades in the queue already have a saved review - used for
    # both the "N of M (K reviewed)" counter and the jump dropdown's
    # 🟢/⚪ markers just below. A GROUPED step counts as reviewed only
    # once every one of its members does (see the save loop further
    # down - they're always written together in one click).
    reviewed_keys = {
        (r["symbol"], r["entry_date"].isoformat(), r["exit_date"].isoformat(),
         r["direction"], r["quantity"], r["buy_price"], r["sell_price"])
        for r in report["reviews"]
    }

    def _group_reviewed(group):
        return all(_trade_key(m) in reviewed_keys for m in group)

    reviewed_count = sum(1 for group in queue if _group_reviewed(group))

    header_cols = st.columns([5, 1])
    header_cols[0].subheader(
        f"Reviewing {index + 1} of {len(queue)} ({reviewed_count} reviewed): {trade_label(trade)}")
    if header_cols[1].button("Exit Session", key=f"{key_prefix}_exit"):
        # Deliberately does NOT clear the persisted progress - exiting
        # mid-session is exactly the "didn't finish" case the saved
        # progress is for, so it's still there to resume next time.
        del st.session_state[sk.REVIEW_SESSION]
        st.rerun()
    st.progress(index / len(queue))

    # Jump straight to any trade in the queue - marked 🟢 already
    # reviewed vs ⚪ not yet, so it doubles as a progress map. The
    # widget's key includes `index`, not just the report id - that
    # forces a BRAND NEW key (freshly re-seeded to wherever we actually
    # landed) every time the index changes for ANY reason (this
    # dropdown, Previous, Save & Next, Skip), instead of trying to
    # manually keep a stable widget's remembered value in sync with
    # session["index"] from several different directions.
    jump_labels = [
        f"{'🟢' if _group_reviewed(group) else '⚪'} {i + 1}. {trade_label(_combine_trade_group(group))}"
        for i, group in enumerate(queue)
    ]
    jump_choice = st.selectbox(
        "Jump to a trade", options=jump_labels, index=index,
        key=f"review_jump_select_{session['report_id']}_{index}")
    jump_index = jump_labels.index(jump_choice)
    if jump_index != index:
        _jump_review_session(conn, session, jump_index)

    render_trade_facts(conn, trade)
    st.divider()

    # The Timeframe control itself is rendered further down, alongside
    # Save & Next/Skip (see controls_col below), not above the chart
    # like the plain single-trade view still does - but the chart needs
    # to know which timeframe to fetch/show before that widget renders.
    # This reads whatever was chosen on a PRIOR run (default "Daily" the
    # very first time this trade is shown) straight from session_state,
    # under the exact same key the radio widget itself uses further
    # down - reading a widget's key before that widget renders this run
    # is fine, it's only ASSIGNING to it after creation that Streamlit
    # rejects.
    timeframe_key = f"{key_prefix}_timeframe"
    timeframe_options = list(charting.TIMEFRAMES.keys())
    timeframe_label = st.session_state.get(timeframe_key, "Daily")

    _timeframe_label, settings, chart_rendered, current_view_range = render_trade_chart(
        conn, trade, key_prefix, anchor_id=anchor_id, timeframe_label=timeframe_label, exits=exits)

    if should_scroll:
        ui.scroll_to_anchor(anchor_id)

    if not chart_rendered:
        # No price data for this one right now - nothing to capture or
        # journal against, so the only sensible move is on to the next
        # trade.
        nav_cols = st.columns([1, 1, 4])
        if nav_cols[0].button("← Previous", disabled=index == 0, key=f"{key_prefix}_previous_nodata"):
            _jump_review_session(conn, session, index - 1)
        if nav_cols[1].button("Skip →", key=f"{key_prefix}_skip"):
            _advance_review_session(conn, session)
        return

    pending = session.setdefault("pending_snapshots", {})

    # One single row, left to right: notes box (widest), Save this
    # timeframe + Timeframe selector, Previous/Save & Next/Skip.
    # Nothing here needs to be inside an st.form() anymore (see
    # _advance_review_session() - Save & Next/Skip both move to a new
    # trade with a fresh key_prefix, so there's nothing to "clear on
    # submit"; this widget instance just never renders again), which is
    # what makes a single st.columns() band - and true flush alignment
    # with no gap - possible at all.
    notes_col, timeframe_col, buttons_col, checkbox_col = st.columns([3, 1, 1, 0.6])

    # Same shape as Shortlist's Journal Session "Tweet" checkbox (see
    # render_journal_box()) - checked here, it's acted on down at
    # "Save & Next →" below, reusing whatever chart snapshot is ALREADY
    # guaranteed to exist by then (the Daily one - see the guaranteed-
    # baseline capture there) rather than building a new one, unlike
    # the Journal Session side of this feature which has no snapshot
    # available yet at that point and has to build one on the spot.
    post_to_x = checkbox_col.checkbox(
        "Tweet", key=f"{key_prefix}_post_to_x",
        help="Post this chart + these notes to X after saving")

    if timeframe_col.button("📸 Save this timeframe", key=f"{key_prefix}_capture"):
        # Passing current_view_range means this captures wherever the
        # chart's actually been panned/zoomed to (if at all) instead of
        # always resetting to the default entry/exit-date-derived view -
        # see charting.build_trade_review_snapshot()'s own docstring.
        with st.spinner(f"Saving {timeframe_label.lower()} snapshot..."):
            snapshot = charting.build_trade_review_snapshot(
                trade["symbol"], trade["entry_date"], trade["date"], trade["buy_price"], trade["sell_price"],
                trade["direction"], timeframe_label, settings, view_range_override=current_view_range,
                exits=exits)
        if snapshot is not None:
            pending[timeframe_label] = snapshot
        else:
            st.warning(f"No price data available to save a {timeframe_label.lower()} snapshot right now.")

    timeframe_col.selectbox(
        "Timeframe", options=timeframe_options, index=timeframe_options.index(timeframe_label),
        key=timeframe_key)

    already_saved_timeframes = set(pending) | (set(existing_review["snapshots"]) if existing_review else set())
    if already_saved_timeframes:
        timeframe_col.caption(f"Already captured: {', '.join(sorted(already_saved_timeframes))}")

    if should_scroll:
        ui.focus_textarea("Trade Review Notes")

    # Keyed on whether a saved review exists, not just `key_prefix` -
    # `key_prefix` alone stays IDENTICAL across visits to this same
    # index (Previous/the jump dropdown don't change it), and Streamlit
    # only honors `value=` the FIRST time a given key is ever created in
    # a session. Revisiting a trade that got saved AFTER this key first
    # existed needs a genuinely NEW key to actually show the now-saved
    # notes instead of silently keeping whatever blank/stale value the
    # box had the first time it was ever rendered this session.
    notes_key = f"{key_prefix}_notes_{'reviewed' if existing_review else 'new'}"
    notes = notes_col.text_area(
        "Trade Review Notes", value=(existing_review["notes"] if existing_review else "") or "",
        height=68, key=notes_key)

    # Same "new key when a saved review exists" reasoning as notes_key
    # above - a trade revisited after being tagged needs a fresh key to
    # actually show the saved tags instead of Streamlit silently keeping
    # whatever blank default this widget had the first time it rendered.
    tags_key = f"{key_prefix}_tags_{'reviewed' if existing_review else 'new'}"
    tags = notes_col.multiselect(
        "Tags", options=TRADE_REVIEW_TAGS,
        default=(existing_review["tags"] if existing_review else []),
        key=tags_key)

    clicked = None
    if buttons_col.button("← Previous", width="stretch", disabled=index == 0, key=f"{key_prefix}_previous"):
        _jump_review_session(conn, session, index - 1)
    if buttons_col.button("Save & Next →", type="primary", width="stretch", key=f"{key_prefix}_save_next"):
        clicked = "Save & Next →"
    if buttons_col.button("Skip", width="stretch", key=f"{key_prefix}_skip_btn"):
        clicked = "Skip"

    if clicked == "Save & Next →":
        # Daily is always saved, even if never explicitly captured above -
        # every other timeframe stays opt-in, on top of this guaranteed
        # baseline. Skipped if it's already in `pending`, OR already
        # saved on an existing review being re-visited - no need to
        # re-fetch and overwrite an unchanged Daily snapshot just
        # because a note got tweaked.
        if "Daily" not in already_saved_timeframes:
            with st.spinner("Saving Daily snapshot..."):
                daily_snapshot = charting.build_trade_review_snapshot(
                    trade["symbol"], trade["entry_date"], trade["date"], trade["buy_price"], trade["sell_price"],
                    trade["direction"], "Daily", settings, exits=exits)
            if daily_snapshot is not None:
                pending["Daily"] = daily_snapshot
        # Writes the SAME notes/snapshots/tags to EVERY member of this
        # step, not just `trade` (the blended stand-in used for display
        # above) - a grouped buy lot (see _group_trades_into_lots())
        # should read as one review no matter which of its member exit
        # dates you later look it up by (the Past Review Reports list,
        # the PDF). Each member is looked up individually
        # rather than trusting `existing_review` for all of them, so a
        # lot that was only PARTLY saved before (e.g. an interrupted
        # earlier session) still gets its missing member(s) inserted
        # instead of skipped.
        for member in members:
            member_existing = database.get_review_for_trade(conn, session["report_id"], member)
            if member_existing:
                database.update_trade_review(conn, member_existing["id"], notes, pending, tags)
            else:
                database.save_trade_review(conn, session["report_id"], member, notes, pending, tags)

        if post_to_x:
            # The Daily snapshot just guaranteed above always wins as
            # the tweet image if present; falls back to whatever OTHER
            # timeframe was manually captured on the rare chance Daily
            # itself had no price data (daily_snapshot is None above).
            tweet_image = pending.get("Daily") or next(iter(pending.values()), None)
            if tweet_image is not None:
                st.session_state[sk.PENDING_TWEET] = {
                    "symbol": trade["symbol"], "image": tweet_image,
                    "caption": twitter_post.build_caption(notes, trade["symbol"]), "session_key": sk.REVIEW_SESSION,
                }
                st.rerun()
            else:
                st.warning("No chart snapshot available to tweet - review saved, skipping the tweet.")
                _advance_review_session(conn, session)
        else:
            _advance_review_session(conn, session)
    elif clicked == "Skip":
        _advance_review_session(conn, session)


def render_review_selection(conn, trades):
    """
    Step one of starting a Review Session: pick a date range (filtered
    on EXIT date, not entry date - "review trades that closed in this
    period" is the natural framing for a periodic look-back, unlike the
    plain single-trade view's filter below which is about entry date),
    then check off exactly which of the matching trades to actually
    step through - reviewing is deliberate, not "every trade in this
    range whether you want to or not."
    """
    st.subheader("Select trades to review")

    exit_dates = [t["date"].date() for t in trades]
    min_exit, max_exit = min(exit_dates), max(exit_dates)

    def clamped_preset(start, end):
        """Clamps a preset range to the actual trade history's bounds
        (date_input raises if given a value outside its min/max) -
        every week/month option below is built FROM a real exit date,
        so this only ever narrows a range that already contains at
        least one trade, never invalidates it."""
        return max(start, min_exit), min(end, max_exit)

    def month_end(first_of_month):
        next_month = (
            first_of_month.replace(year=first_of_month.year + 1, month=1) if first_of_month.month == 12
            else first_of_month.replace(month=first_of_month.month + 1)
        )
        return next_month - timedelta(days=1)

    # Every distinct Monday-Sunday week, and every distinct calendar
    # month, that actually has at least one trade closed in it - most
    # recent first - so these dropdowns only ever offer a period worth
    # reviewing, not a blind calendar grid full of empty stretches.
    week_starts = sorted({d - timedelta(days=d.weekday()) for d in exit_dates}, reverse=True)
    month_starts = sorted({d.replace(day=1) for d in exit_dates}, reverse=True)
    week_options = {f"{w:%m/%d/%Y} - {w + timedelta(days=6):%m/%d/%Y}": w for w in week_starts}
    month_options = {f"{m:%B %Y}": m for m in month_starts}

    # Each dropdown applies to the date_input's OWN session_state value
    # (its key, below) and reruns - a faster way to fill in the same
    # picker, not a second, parallel source of truth for the range.
    # Compared against the last label actually applied (not just
    # "isn't the placeholder") so re-rendering after that rerun doesn't
    # re-trigger the exact same apply-and-rerun forever.
    preset_cols = st.columns([2, 2, 3])
    week_choice = preset_cols[0].selectbox(
        "Jump to a week", options=["Choose a week..."] + list(week_options), key="review_week_picker")
    if week_choice != "Choose a week..." and week_choice != st.session_state.get(sk.APPLIED_WEEK_CHOICE):
        st.session_state[sk.APPLIED_WEEK_CHOICE] = week_choice
        monday = week_options[week_choice]
        st.session_state[sk.REVIEW_DATE_RANGE] = clamped_preset(monday, monday + timedelta(days=6))
        st.session_state[sk.REVIEW_PRECHECK] = True
        st.rerun()

    month_choice = preset_cols[1].selectbox(
        "Jump to a month", options=["Choose a month..."] + list(month_options), key="review_month_picker")
    if month_choice != "Choose a month..." and month_choice != st.session_state.get(sk.APPLIED_MONTH_CHOICE):
        st.session_state[sk.APPLIED_MONTH_CHOICE] = month_choice
        first_of_month = month_options[month_choice]
        st.session_state[sk.REVIEW_DATE_RANGE] = clamped_preset(first_of_month, month_end(first_of_month))
        st.session_state[sk.REVIEW_PRECHECK] = True
        st.rerun()

    date_range = st.date_input(
        "Filter by exit date", value=(min_exit, max_exit),
        min_value=min_exit, max_value=max_exit, key=sk.REVIEW_DATE_RANGE,
    )

    range_start = range_end = None
    filtered = trades
    if isinstance(date_range, tuple) and len(date_range) == 2:
        range_start, range_end = date_range
        filtered = [t for t in trades if range_start <= t["date"].date() <= range_end]

    filtered = sorted(filtered, key=lambda t: t["date"])

    if not filtered:
        st.info("No trades match this date range.")
    else:
        st.caption(f"{len(filtered)} trade(s) in this range - check the ones you want to review.")

    # Only true for the ONE render right after a week/month dropdown
    # just filled in the range above - pop (not get) so it applies
    # exactly once, not to every trade that ever shows up under this
    # filter afterward (a later manual widening of the date range, or
    # even just toggling some OTHER checkbox, also reruns this whole
    # script). A checkbox's `value=` only matters the very first time
    # its own key is instantiated anyway (see the key comment just
    # below), which is exactly this same one render - after that,
    # Streamlit remembers whatever the user actually left it at.
    precheck = st.session_state.pop(sk.REVIEW_PRECHECK, False)

    def _checkbox_key(i, t):
        return f"review_pick_{i}_{_trade_key(t)}"

    if filtered:
        select_cols = st.columns([1, 1, 4])
        # Sets every CURRENTLY FILTERED trade's checkbox state directly,
        # rather than reusing the `_review_precheck`-on-first-render
        # trick above - that trick only seeds a checkbox's value the
        # FIRST time its key is ever created, so it can't retroactively
        # change boxes that already exist from an earlier render (e.g.
        # after manually toggling a few, or after the date range/preset
        # already rendered this same list once).
        if select_cols[0].button("Select All", key="review_select_all"):
            for i, t in enumerate(filtered):
                st.session_state[_checkbox_key(i, t)] = True
            st.rerun()
        if select_cols[1].button("Clear All", key="review_clear_all"):
            for i, t in enumerate(filtered):
                st.session_state[_checkbox_key(i, t)] = False
            st.rerun()

    checked = []
    with st.container(height=300):
        # Keyed by loop position, not just _trade_key(t) - belt and
        # suspenders on top of that key already being strengthened to
        # include quantity/prices (see _trade_key()'s own docstring for
        # the real duplicate-trade case that motivated both fixes).
        for i, t in enumerate(filtered):
            if st.checkbox(trade_label(t), value=precheck, key=_checkbox_key(i, t)):
                checked.append(t)

    action_cols = st.columns([1, 1, 3])
    if action_cols[0].button("Begin Review", type="primary", disabled=not checked):
        # A buy lot exited across several sells on different days (see
        # _group_trades_into_lots()) becomes ONE step here, even though
        # the checklist above still listed each sell as its own line -
        # grouping happens now, not earlier, so you can still pick which
        # of a lot's exits to include just like any other trade.
        queue = _group_trades_into_lots(checked)
        report_id = database.create_review_report(conn, range_start, range_end)
        st.session_state[sk.REVIEW_SESSION] = {
            "report_id": report_id, "queue": queue, "index": 0, "pending_snapshots": {},
        }
        database.save_review_session_progress(conn, report_id, _queue_natural_keys(queue), 0)
        st.session_state[sk.SCROLL_TO_REVIEW_ANCHOR] = True
        del st.session_state[sk.REVIEW_SELECTING]
        st.rerun()
    if action_cols[1].button("Cancel"):
        del st.session_state[sk.REVIEW_SELECTING]
        st.rerun()


def render_trade_table(conn, trades, reviewed_exact, reviewed_loose):
    """
    The trade picker: one row per closed trade with its stats, P/L-type
    columns colored win/loss (the same customizable colors as the fact
    tiles), and a "Journaled" column showing whether the trade has a
    saved review in any Review Session. Click a row to select it
    (the first row is selected until you click another); returns the
    selected trade dict. Column headers sort the table.
    """
    # Each trade is divided by ITS OWN account's Jan 1 balance.
    balances = {}
    account_names = {a["number"]: a["name"] for a in database.get_accounts(conn)}

    rows = []
    for t in trades:
        acct = database.account_for_trade(t)
        if acct not in balances:
            balances[acct] = database.get_account_value(conn, acct)
        stats = trade_stats(
            t["direction"], t["buy_price"], t["sell_price"], t["quantity"], t["profit_loss"],
            t["entry_date"].date(), t["date"].date(), account_value=balances[acct])
        rows.append({
            "Account": account_names.get(t["account"], "Unassigned"),
            "Symbol": t["symbol"] + (" (Short)" if stats["is_short"] else ""),
            "Entry Date": t["entry_date"].date(),
            "Exit Date": t["date"].date(),
            "Entry": stats["entry_price"],
            "Exit": stats["exit_price"],
            "Shares": t["quantity"],
            "P/L": t["profit_loss"],
            "% Change": stats["pct_change"],
            "Days Held": stats["days_held"],
            "Entry % of Acct": stats["pct_of_account"],
            "Equity Contrib. %": stats["equity_contribution"],
            "Journaled": "✓ Journaled" if is_trade_journaled(t, reviewed_exact, reviewed_loose) else "Not yet",
        })
    df = pd.DataFrame(rows)

    win_color = charting.win_loss_color(True)
    loss_color = charting.win_loss_color(False)

    def color_outcome(value):
        if pd.isna(value):
            return ""
        return f"color: {win_color if value >= 0 else loss_color}; font-weight: 600"

    def color_journaled(value):
        return "" if value.startswith("✓") else "opacity: 0.55"

    outcome_columns = ["P/L", "% Change", "Equity Contrib. %"]
    styled = (
        df.style
        .map(color_outcome, subset=outcome_columns)
        .map(color_journaled, subset=["Journaled"])
        .format({
            "Entry Date": "{:%m/%d/%Y}", "Exit Date": "{:%m/%d/%Y}",
            "Entry": "${:,.2f}", "Exit": "${:,.2f}", "Shares": "{:,.0f}",
            "P/L": "{:+,.2f}", "% Change": "{:+,.2f}%", "Days Held": "{:,.0f}",
            "Entry % of Acct": "{:,.2f}%", "Equity Contrib. %": "{:+,.2f}%",
        }, na_rep="")
    )

    event = st.dataframe(
        styled, hide_index=True, width="stretch", height=min(40 + 35 * len(df), 420),
        on_select="rerun", selection_mode="single-row", key="trade_table")
    selected_rows = event.selection.rows
    selected_index = selected_rows[0] if selected_rows and selected_rows[0] < len(trades) else 0
    st.caption(f"{len(df)} trade(s) - click a row to view it below.")
    return trades[selected_index]


# --- Page body ----------------------------------------------------------

trades = load_trades()

if not trades:
    st.info("No trades found yet.")
    st.page_link(
        "pages/5_Settings.py",
        label="Import your trade history to get started.",
        icon="↗️",
    )
    st.stop()

conn = database.get_connection()

pending_tweet = st.session_state.get(sk.PENDING_TWEET)
if pending_tweet is not None and pending_tweet.get("session_key") == sk.REVIEW_SESSION:
    # Takes priority over the normal review_session dispatch below -
    # see render_review_session()'s own note on where this gets set,
    # right at "Save & Next →" with the Tweet box checked. The session
    # only actually moves to the next trade once Post/Cancel resolves.
    tweet_result = twitter_post.render_tweet_preview(pending_tweet)
    if tweet_result == "post":
        success, message = twitter_post.post_tweet(pending_tweet["image"], pending_tweet["caption"])
        st.toast(message, icon="✅" if success else "⚠️")
    if tweet_result in ("post", "cancel"):
        del st.session_state[sk.PENDING_TWEET]
        if pending_tweet.get("overview"):
            # A ticker overview's tweet: the session stays where it is
            # (the overview was already marked seen), so this just
            # shows that ticker's first trade next.
            st.rerun()
        else:
            _advance_review_session(conn, st.session_state[sk.REVIEW_SESSION])
elif st.session_state.get(sk.REVIEW_SESSION) is not None:
    render_review_session(conn)
elif st.session_state.get(sk.REVIEW_SELECTING):
    render_review_selection(conn, trades)
else:
    # An unfinished Review Session from earlier (or before the tab was
    # closed, or the app went idle) - see database.get_review_session_
    # progress(). Rebuilt against TODAY's real closed trades, then
    # filtered down to the saved order - a trade no longer matching
    # (edited/re-imported transactions) is silently dropped.
    saved_progress = database.get_review_session_progress(conn)
    if saved_progress:
        resumed_queue = _reorder_for_resume(trades, saved_progress["queue"])
        resume_index = min(saved_progress["current_index"], len(resumed_queue))
        if resumed_queue and resume_index < len(resumed_queue):
            st.info(f"You have an unfinished Review Session ({resume_index + 1} of {len(resumed_queue)}).")
            resume_cols = st.columns([1, 1, 3])
            if resume_cols[0].button("▶ Resume Review", type="primary"):
                st.session_state[sk.REVIEW_SESSION] = {
                    "report_id": saved_progress["report_id"], "queue": resumed_queue,
                    "index": resume_index, "pending_snapshots": {},
                }
                st.session_state[sk.SCROLL_TO_REVIEW_ANCHOR] = True
                st.rerun()
            if resume_cols[1].button("Discard", key="discard_review"):
                database.delete_review_report(conn, saved_progress["report_id"])
                database.clear_review_session_progress(conn)
                st.rerun()
            st.divider()
        else:
            # Nothing left worth resuming (every trade in it is gone) -
            # clean up quietly instead of leaving a dead row behind.
            database.delete_review_report(conn, saved_progress["report_id"])
            database.clear_review_session_progress(conn)

    if st.button("🔍 Start Review Session"):
        st.session_state[sk.REVIEW_SELECTING] = True
        st.rerun()
    with st.expander("Past Review Reports"):
        review_browser.render_past_reviews(conn)
    st.divider()

    reviewed_exact, reviewed_loose = database.get_reviewed_trade_keys(conn)

    trades_sorted = sorted(trades, key=lambda t: t["date"], reverse=True)

    entry_dates = [t["entry_date"].date() for t in trades_sorted]
    min_entry_date, max_entry_date = min(entry_dates), max(entry_dates)
    all_symbols = sorted({t["symbol"] for t in trades_sorted})

    filter_cols = st.columns([2, 2, 1])
    date_range = filter_cols[0].date_input(
        "Filter by entry date", value=(min_entry_date, max_entry_date),
        min_value=min_entry_date, max_value=max_entry_date,
    )
    selected_symbols = filter_cols[1].multiselect(
        "Filter by ticker", options=all_symbols, default=all_symbols, key="trade_analyzer_ticker_filter",
    )

    journaled_filter = filter_cols[2].selectbox(
        "Journaled", ["All", "Not journaled", "Journaled"], key="trade_analyzer_journaled_filter")

    # date_input in range mode returns a single date until both ends
    # have been picked - only filter once we actually have a (start,
    # end) pair, so the list doesn't collapse to nothing while a user
    # is mid-pick.
    if isinstance(date_range, tuple) and len(date_range) == 2:
        range_start, range_end = date_range
        trades_sorted = [t for t in trades_sorted if range_start <= t["entry_date"].date() <= range_end]

    trades_sorted = [t for t in trades_sorted if t["symbol"] in selected_symbols]

    if journaled_filter != "All":
        want_journaled = journaled_filter == "Journaled"
        trades_sorted = [t for t in trades_sorted if is_trade_journaled(t, reviewed_exact, reviewed_loose) == want_journaled]

    if not trades_sorted:
        st.info("No trades match these filters.")
        st.stop()

    trade = render_trade_table(conn, trades_sorted, reviewed_exact, reviewed_loose)

    render_trade_facts(conn, trade)
    st.divider()

    _timeframe_label, _settings, chart_rendered, _view_range = render_trade_chart(conn, trade, "trade_analyzer")
    if not chart_rendered:
        st.stop()
