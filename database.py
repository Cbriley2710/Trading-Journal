"""
Database
=====================
This is the "source of truth" for your trade history. It used to be a
SQLite file (a database that lives in one file on this computer) - now
it's a hosted Postgres database (via Neon), so both this computer's
scripts AND the hosted dashboard can read/write the same data from
anywhere. Postgres is a database that runs on a server rather than
living in a single file - "hosted Postgres" just means someone else
(Neon, for free, on their small tier) runs that server for you.

WHERE THE CONNECTION INFO COMES FROM: `st.secrets["DATABASE_URL"]`.
This is Streamlit's built-in way of keeping secrets (passwords,
connection strings) OUT of your actual code - locally, it reads a
`.streamlit/secrets.toml` file (which is deliberately excluded from
Git via .gitignore, so it's never uploaded anywhere); once deployed,
Streamlit Community Cloud has its own secrets page you paste the same
value into. This works even in scripts like import_trades.py that
aren't run with `streamlit run` - `st.secrets` just reads the file, no
running app required.

WHAT'S STORED, IN THREE TABLES (a "table" is just a grid of rows and
columns, like a spreadsheet sheet, but one a database can search
through quickly):

  - `transactions`: one row per raw buy or sell, either from a
    Fidelity/Schwab CSV export or pulled automatically from SnapTrade
    (same normalized shape either way - see `load_transactions()` in
    analyze_trades.py and `fetch_activities()` in snaptrade_sync.py).
    Every import, from either source, only adds genuinely new rows -
    see `_insert_transactions()` below for how that's shared and kept
    duplicate-safe.

  - `trades`: one row per completed (matched buy+sell) trade - the
    result of running FIFO matching (see analyze_trades.py) over
    everything in `transactions`. Unlike `transactions`, this table is
    just wiped and recalculated fresh every time (see
    `rebuild_trades()`), since matching is quick and this way there's
    never a risk of it getting out of sync with `transactions`.

  - `logbook_entries`: one row per (symbol, calendar day) - the daily
    journal notes and Plan Entry/Stop behind the Shortlist page. (Old rows
    may still hold an archived chart_image from when a Logbook page
    existed - nothing reads or writes it any more.)

  - `watchlist`: tickers you've manually added to track on the
    Shortlist page, independent of whether you actually hold a
    position in them. A ticker stays here until you remove it - see `add_to_watchlist()` /
    `remove_from_watchlist()` below.

  - `chart_preferences`: a single saved row remembering which moving
    averages you've added to the chart (periods + their colors), so
    they're still there the next time you open the app, on any device -
    see `get_chart_preferences()` / `save_chart_preferences()` below.
"""

import os
import time
from datetime import datetime

import psycopg2
from psycopg2.extras import Json, execute_values
import streamlit as st

import snaptrade_sync
import timeutil
from analyze_trades import (
    detect_csv_source,
    load_deposits,
    load_transactions,
    load_transactions_schwab,
    match_trades_lifo,
)


def _get_database_url():
    try:
        return st.secrets["DATABASE_URL"]
    except Exception:
        pass

    # Falls back to a plain environment variable when st.secrets has
    # nothing to read from (e.g. .streamlit/secrets.toml doesn't exist) -
    # this is how nightly_archive.py gets its connection string when
    # GitHub Actions runs it, since there's no Streamlit secrets file
    # in that environment, just a repository secret set as an env var.
    database_url = os.environ.get("DATABASE_URL")
    if database_url:
        return database_url

    raise RuntimeError(
        "No DATABASE_URL found. Copy .streamlit/secrets.toml.example to "
        ".streamlit/secrets.toml and fill in your Neon connection string "
        "(or set a DATABASE_URL environment variable)."
    )


# Whether this process has already made sure every table/column exists.
# A page render opens several separate connections (one per section),
# and running the schema setup on every single one caused a real
# deadlock: an ALTER TABLE needs an exclusive lock on its table, and an
# earlier connection from the SAME page that had merely SELECTed from
# that table was still holding a read lock open - so the second
# connection waited forever. Running init_db() once per process (the
# first connection) avoids that entirely, and makes every later
# connection faster too.
_schema_ready = False


def get_connection():
    """Opens a connection to the hosted Postgres database - the first
    call in this process also makes sure every table exists."""
    global _schema_ready
    conn = _connect_with_retry()
    if not _schema_ready:
        init_db(conn)
        _schema_ready = True
    return conn


def _connect_with_retry():
    """
    Connects to Neon with a 10-second connect_timeout (instead of no
    timeout at all, which let an unreachable/very-slow-to-wake database
    hang the entire page rather than fail visibly) and one retry after
    a short pause. Neon's free tier suspends an idle database and takes
    a few seconds to wake back up on the next connection - the first
    attempt after a while away sometimes lands right in that window.
    A second, still-failing attempt is treated as a real problem (bad
    credentials, Neon actually down) and raises normally rather than
    retrying forever.
    """
    try:
        return psycopg2.connect(_get_database_url(), connect_timeout=10)
    except psycopg2.OperationalError:
        time.sleep(3)
        return psycopg2.connect(_get_database_url(), connect_timeout=10)


def _column_exists(cur, table, column):
    """Whether a column already exists - a plain read, used so the
    ALTER TABLE migrations below (which need an exclusive lock on their
    table) only actually run the one time they have real work to do."""
    cur.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = %s AND column_name = %s",
        (table, column),
    )
    return cur.fetchone() is not None


def _column_type(cur, table, column):
    """The Postgres data type of an existing column (e.g. "date",
    "timestamp without time zone") - same idea as _column_exists above,
    but for the ALTER COLUMN TYPE migrations below, which need to know
    what a column currently is rather than just whether it exists."""
    cur.execute(
        "SELECT data_type FROM information_schema.columns WHERE table_name = %s AND column_name = %s",
        (table, column),
    )
    row = cur.fetchone()
    return row[0] if row else None


def init_db(conn):
    """
    Creates the `transactions` and `trades` tables if they don't
    already exist. Safe to call every time the script runs - it only
    creates them the first time.
    """
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id SERIAL PRIMARY KEY,
            date TIMESTAMP NOT NULL,
            symbol TEXT NOT NULL,
            action TEXT NOT NULL,
            price DOUBLE PRECISION NOT NULL,
            quantity DOUBLE PRECISION NOT NULL,
            UNIQUE (date, symbol, action, price, quantity)
        )
    """)
    # Which importer produced this row ("csv" or "snaptrade") - added
    # after `transactions` already existed, so CREATE TABLE IF NOT
    # EXISTS above won't retroactively add it (guarded like the other
    # migrations here). Existing rows stay NULL ("unknown origin") -
    # see _insert_transactions()'s is_duplicate() for why that's the
    # safe default rather than guessing.
    if not _column_exists(cur, "transactions", "source"):
        cur.execute("""
            ALTER TABLE transactions ADD COLUMN source TEXT
        """)
    # Widened from DATE to TIMESTAMP so a transaction pulled from
    # SnapTrade can keep its real execution time-of-day instead of
    # being flattened to midnight - see snaptrade_sync.fetch_
    # activities()'s own notes on where that time already comes from.
    # A DATE->TIMESTAMP widening is safe: every existing row just
    # becomes a midnight timestamp, the same moment it already meant.
    # Fidelity/Schwab CSV exports never had a time of day to begin
    # with (see analyze_trades.load_transactions()), so CSV-imported
    # rows stay at midnight regardless of this column's type.
    if _column_type(cur, "transactions", "date") == "date":
        cur.execute("ALTER TABLE transactions ALTER COLUMN date TYPE TIMESTAMP")
    # Which brokerage account a transaction belongs to (Fidelity's
    # "Account Number" column from a multi-account export) - NULL means
    # "unassigned": every row imported before accounts were tracked, or
    # from an export that doesn't say (a single-account file, Schwab).
    # An unassigned row gets claimed by the right account the next time
    # a multi-account export containing that same fill is imported (see
    # _insert_transactions()'s "adopt" step).
    if not _column_exists(cur, "transactions", "account"):
        cur.execute("ALTER TABLE transactions ADD COLUMN account TEXT")
    # The old UNIQUE (date, symbol, action, price, quantity) would have
    # treated the SAME fill in two different accounts as one duplicate -
    # replaced by a unique index that also includes the account
    # (COALESCE so two unassigned rows still collide like before).
    # `ON CONFLICT DO NOTHING` in _insert_transactions() works with it.
    cur.execute("ALTER TABLE transactions DROP CONSTRAINT IF EXISTS transactions_date_symbol_action_price_quantity_key")
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS transactions_unique_fill
        ON transactions (date, symbol, action, price, quantity, (COALESCE(account, '')))
    """)
    # Every brokerage account seen in an import: its number (the
    # Fidelity "Account Number") and a display name (starts as Fidelity's
    # own "Account" label like "Individual" or "ROTH" - renameable on
    # the Settings page).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            account_number TEXT PRIMARY KEY,
            name TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id SERIAL PRIMARY KEY,
            symbol TEXT NOT NULL,
            entry_date TIMESTAMP NOT NULL,
            buy_price DOUBLE PRECISION NOT NULL,
            quantity DOUBLE PRECISION NOT NULL,
            exit_date TIMESTAMP NOT NULL,
            sell_price DOUBLE PRECISION NOT NULL,
            profit_loss DOUBLE PRECISION NOT NULL
        )
    """)
    # `trades` already existed before short-position support was added,
    # so CREATE TABLE IF NOT EXISTS above won't retroactively add this
    # column to it - this ADD COLUMN does. Existing rows all get 'LONG'
    # (correct, since every trade imported before this was long-only),
    # and get fully recalculated with real directions the next time
    # rebuild_trades() runs. Guarded by _column_exists so the exclusive
    # table lock ALTER needs is only ever taken the one time there's
    # real work to do.
    if not _column_exists(cur, "trades", "direction"):
        cur.execute("""
            ALTER TABLE trades ADD COLUMN direction TEXT NOT NULL DEFAULT 'LONG'
        """)
    # Same account tag as transactions.account above - rebuild_trades()
    # matches buys to sells separately within each account.
    if not _column_exists(cur, "trades", "account"):
        cur.execute("ALTER TABLE trades ADD COLUMN account TEXT")
    # Same DATE->TIMESTAMP widening as transactions.date above, and for
    # the same reason - rebuild_trades() carries entry_date/exit_date
    # straight through from a transaction's own timestamp, so `trades`
    # needs to be able to hold real time-of-day too, not just flatten
    # it back to midnight on the way in.
    if _column_type(cur, "trades", "entry_date") == "date":
        cur.execute("ALTER TABLE trades ALTER COLUMN entry_date TYPE TIMESTAMP")
    if _column_type(cur, "trades", "exit_date") == "date":
        cur.execute("ALTER TABLE trades ALTER COLUMN exit_date TYPE TIMESTAMP")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS logbook_entries (
            id SERIAL PRIMARY KEY,
            symbol TEXT NOT NULL,
            entry_date DATE NOT NULL,
            notes TEXT,
            chart_image BYTEA,
            archived_at TIMESTAMP,
            UNIQUE (symbol, entry_date)
        )
    """)
    # A watchlist ticker's "trading plan for next time" - the entry/stop
    # prices typed into the Plan Entry/Plan Stop boxes on the Shortlist
    # page (see pages/2_Shortlist.py's render_journal_box()), NULL when
    # no plan's been set for that day. Only ever set for watchlist
    # tickers, never open positions - see render_journal_box()'s own
    # `on_watchlist` gating for why.
    if not _column_exists(cur, "logbook_entries", "plan_entry_price"):
        cur.execute("ALTER TABLE logbook_entries ADD COLUMN plan_entry_price DOUBLE PRECISION")
    if not _column_exists(cur, "logbook_entries", "plan_stop_price"):
        cur.execute("ALTER TABLE logbook_entries ADD COLUMN plan_stop_price DOUBLE PRECISION")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS watchlist (
            id SERIAL PRIMARY KEY,
            symbol TEXT NOT NULL UNIQUE,
            added_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)
    # `watchlist` predates having five separate lists, so CREATE TABLE
    # IF NOT EXISTS alone won't add this column to the existing table -
    # this does (guarded like the trades migration above). Existing
    # tickers land in list 1. A ticker still lives in exactly ONE list
    # (the UNIQUE symbol constraint above stays) - the journal/Logbook
    # is keyed per symbol per day, so the same ticker in two lists
    # would share one journal anyway and just get archived twice a
    # night.
    if not _column_exists(cur, "watchlist", "list_id"):
        cur.execute("""
            ALTER TABLE watchlist ADD COLUMN list_id INTEGER NOT NULL DEFAULT 1
        """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS watchlist_names (
            list_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL
        )
    """)
    # Tracks WHEN a symbol was last removed from every watchlist -
    cur.execute("""
        CREATE TABLE IF NOT EXISTS chart_preferences (
            id INTEGER PRIMARY KEY DEFAULT 1,
            ma_periods TEXT NOT NULL DEFAULT '',
            ma_colors JSONB NOT NULL DEFAULT '{}',
            CONSTRAINT single_row CHECK (id = 1)
        )
    """)
    # `chart_preferences` predates the SMA/EMA toggle - existing rows all
    # get 'SMA' (correct, since a plain rolling average is what every
    # moving average on this app's charts was before this existed).
    if not _column_exists(cur, "chart_preferences", "ma_type"):
        cur.execute("ALTER TABLE chart_preferences ADD COLUMN ma_type TEXT NOT NULL DEFAULT 'SMA'")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS position_stops (
            symbol TEXT PRIMARY KEY,
            stop_loss DOUBLE PRECISION,
            updated_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)
    # stop_loss used to be NOT NULL, back when a row only ever existed
    # for a symbol that had a real dollar stop set. Now a row can also
    # exist purely to hold this symbol's MA Stop Rule settings (see the
    # ma_* columns below) before any dollar stop has been set - DROP
    # NOT NULL is safe to run every time (a no-op once already
    # dropped), unlike ADD COLUMN, so no _column_exists guard is
    # needed here.
    cur.execute("ALTER TABLE position_stops ALTER COLUMN stop_loss DROP NOT NULL")
    # The MA Stop Rule (see ma_strategy.py): an open position can opt
    # into tracking itself against a moving average, either as an
    # informational signal ("manual") or as something that actively
    # trails the stop-loss up to the MA once it's cleared cost basis
    # by enough ("auto") - see pages/4_Open_Positions.py. Every ma_*
    # column except mode is nullable on purpose - NULL means "use the
    # global default from strategy_settings instead of a per-position
    # override" (see database.get_position_ma_settings()).
    if not _column_exists(cur, "position_stops", "ma_stop_mode"):
        cur.execute("ALTER TABLE position_stops ADD COLUMN ma_stop_mode TEXT NOT NULL DEFAULT 'off'")
    if not _column_exists(cur, "position_stops", "ma_period"):
        cur.execute("ALTER TABLE position_stops ADD COLUMN ma_period INTEGER")
    if not _column_exists(cur, "position_stops", "ma_closes_threshold"):
        cur.execute("ALTER TABLE position_stops ADD COLUMN ma_closes_threshold INTEGER")
    if not _column_exists(cur, "position_stops", "ma_unlock_pct"):
        cur.execute("ALTER TABLE position_stops ADD COLUMN ma_unlock_pct DOUBLE PRECISION")
    if not _column_exists(cur, "position_stops", "ma_approach_pct"):
        cur.execute("ALTER TABLE position_stops ADD COLUMN ma_approach_pct DOUBLE PRECISION")
    if not _column_exists(cur, "position_stops", "ma_extended_pct"):
        cur.execute("ALTER TABLE position_stops ADD COLUMN ma_extended_pct DOUBLE PRECISION")
    # An append-only log of every time set_stop_loss() below actually
    # sets a real stop - position_stops itself only ever holds the
    # CURRENT stop per symbol (overwritten on every edit, see
    # set_stop_loss()'s own note), so there was no way to answer "did
    # THIS closed trade ever have a stop set during its life" once the
    # position closed or a later trade reused the same symbol. A trade
    # counts as "protected" if a row here falls between its entry and
    # exit date.
    # Starts empty, so only trades closed AFTER this table existed can
    # ever be scored - a known, accepted gap (nothing before this can
    # be retroactively known).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS stop_loss_events (
            id SERIAL PRIMARY KEY,
            symbol TEXT NOT NULL,
            stop_loss DOUBLE PRECISION NOT NULL,
            set_at TIMESTAMP NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS account_settings (
            id INTEGER PRIMARY KEY DEFAULT 1,
            account_value DOUBLE PRECISION,
            updated_at TIMESTAMP,
            CONSTRAINT single_row CHECK (id = 1)
        )
    """)
    # The Jan 1 starting balance, one row PER ACCOUNT (this replaces the
    # old single-row account_settings table, which is left in place but
    # no longer read). account = '' is the "unassigned" bucket - the
    # old single balance is copied there once, below, so nothing is lost.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS account_balances (
            account TEXT PRIMARY KEY,
            jan1_balance DOUBLE PRECISION NOT NULL,
            updated_at TIMESTAMP
        )
    """)
    cur.execute("SELECT 1 FROM account_balances LIMIT 1")
    if cur.fetchone() is None:
        cur.execute("""
            INSERT INTO account_balances (account, jan1_balance, updated_at)
            SELECT '', account_value, updated_at FROM account_settings
            WHERE id = 1 AND account_value IS NOT NULL
        """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_reports (
            report_date DATE PRIMARY KEY,
            generated_at TIMESTAMP NOT NULL
        )
    """)
    # One row, tracking the "new trades since your last CSV upload"
    # window (see record_csv_upload()/get_new_trades_since_last_upload()
    # below) - shown on the Journal Session's Today's Thoughts step and
    # the Daily Report cover page, so a trade taken since you last
    # checked in doesn't get missed before journaling. cutoff_id/
    # previous_cutoff_id are transactions.id values (insertion order),
    # NOT dates - a CSV-imported transaction's own date always flattens
    # to midnight with no time-of-day (see the transactions.date
    # comment above), which would make same-day-upload comparisons
    # unreliable; insertion order has no such ambiguity. uploaded_at is
    # kept purely for display ("last uploaded Aug 10, 2:15pm").
    cur.execute("""
        CREATE TABLE IF NOT EXISTS csv_upload_tracking (
            id INTEGER PRIMARY KEY DEFAULT 1,
            uploaded_at TIMESTAMP,
            cutoff_id INTEGER NOT NULL DEFAULT 0,
            previous_cutoff_id INTEGER NOT NULL DEFAULT 0,
            CONSTRAINT single_row CHECK (id = 1)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS deposits (
            id SERIAL PRIMARY KEY,
            deposit_date DATE NOT NULL,
            amount DOUBLE PRECISION NOT NULL
        )
    """)
    # Which account a deposit/withdrawal went into (NULL = unassigned,
    # same convention as transactions.account).
    if not _column_exists(cur, "deposits", "account"):
        cur.execute("ALTER TABLE deposits ADD COLUMN account TEXT")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS chart_drawings (
            id SERIAL PRIMARY KEY,
            symbol TEXT NOT NULL,
            shape_type TEXT NOT NULL,
            x0 TEXT NOT NULL,
            y0 DOUBLE PRECISION NOT NULL,
            x1 TEXT,
            y1 DOUBLE PRECISION,
            color TEXT NOT NULL,
            width DOUBLE PRECISION NOT NULL,
            opacity DOUBLE PRECISION NOT NULL
        )
    """)
    # Global defaults for the MA Stop Rule (see ma_strategy.py) - one
    # row, edited on the Settings page. Any individual open position
    # can override any of these (see position_stops.ma_* columns
    # above); a position that hasn't customized a field just uses
    # whatever's saved here.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS strategy_settings (
            id INTEGER PRIMARY KEY DEFAULT 1,
            ma_period INTEGER NOT NULL DEFAULT 21,
            closes_threshold INTEGER NOT NULL DEFAULT 2,
            unlock_pct DOUBLE PRECISION NOT NULL DEFAULT 5.0,
            approach_pct DOUBLE PRECISION NOT NULL DEFAULT 1.0,
            extended_pct DOUBLE PRECISION NOT NULL DEFAULT 10.0,
            CONSTRAINT single_row CHECK (id = 1)
        )
    """)
    # Position Management settings - the "ideal" baseline position size
    # (as a % of account value) plus the rules for automatically scaling
    # that baseline up/down based on recent win/loss performance (see
    # position_sizing.py). One row, edited on the Settings page.
    # tier_pcts is a JSON list like [100, 75, 50, 25] - tier 0 (index 0)
    # is always the "full size" tier (100% of the ideal baseline).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS position_sizing_settings (
            id INTEGER PRIMARY KEY DEFAULT 1,
            ideal_baseline_pct DOUBLE PRECISION NOT NULL DEFAULT 2.0,
            window_size INTEGER NOT NULL DEFAULT 5,
            loss_threshold INTEGER NOT NULL DEFAULT 3,
            win_threshold INTEGER NOT NULL DEFAULT 4,
            tier_pcts JSONB NOT NULL DEFAULT '[100, 75, 50, 25]',
            CONSTRAINT single_row CHECK (id = 1)
        )
    """)
    # Position Management's current state - which tier you're sitting at
    # right now, plus a memory of the last rolling window that actually
    # caused a step in each direction. That memory is what stops the
    # tier from being pushed further every single time the app re-checks
    # it (see position_sizing.evaluate_position_sizing()) - a step only
    # happens again once the window has genuinely changed since the last
    # one in that same direction.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS position_sizing_state (
            id INTEGER PRIMARY KEY DEFAULT 1,
            current_tier_index INTEGER NOT NULL DEFAULT 0,
            last_down_window_key TEXT,
            last_up_window_key TEXT,
            updated_at TIMESTAMP,
            CONSTRAINT single_row CHECK (id = 1)
        )
    """)
    # Adjustable layout preferences - starting with how wide each
    # column of the Open Positions table is (see get_open_positions_
    # column_widths() below). One JSONB blob rather than a column per
    # setting, since this is just relative UI proportions, not
    # structured data anything else needs to query.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ui_settings (
            id INTEGER PRIMARY KEY DEFAULT 1,
            open_positions_column_widths JSONB NOT NULL DEFAULT '{}',
            CONSTRAINT single_row CHECK (id = 1)
        )
    """)
    # Which of the Dashboard's chart sections to show - a JSON list of
    # section names (see get_dashboard_visible_sections() below). NULL
    # (nothing saved yet) means "show everything," so this stays a no-op
    # until the Dashboard's own Filters sidebar is actually used.
    if not _column_exists(cur, "ui_settings", "dashboard_visible_sections"):
        cur.execute("ALTER TABLE ui_settings ADD COLUMN dashboard_visible_sections JSONB")
    # A custom app-wide background image, uploaded on the Settings page
    # (see get_background_image()/save_background_image() below) and
    # applied via CSS injected in nav.render_top_nav() - which every
    # page calls - so this shows up everywhere, not just Settings.
    # `background_image_mime` (e.g. "image/png") is what was actually
    # uploaded, needed to build a correct data: URI - guessing wrong
    # here still often displays fine (browsers are lenient), but there's
    # no reason to guess when the upload already told us.
    if not _column_exists(cur, "ui_settings", "background_image"):
        cur.execute("ALTER TABLE ui_settings ADD COLUMN background_image BYTEA")
    if not _column_exists(cur, "ui_settings", "background_image_mime"):
        cur.execute("ALTER TABLE ui_settings ADD COLUMN background_image_mime TEXT")
    # A customizable accent color for the interactive chart's toolbar
    # (active tool highlight, hover tooltip border - see charting.py's
    # _component_theme_colors()), set on the Settings page. NULL (never
    # saved, or reset) means "use the app's built-in default," same
    # NULL-means-default convention as dashboard_visible_sections above.
    if not _column_exists(cur, "ui_settings", "accent_color"):
        cur.execute("ALTER TABLE ui_settings ADD COLUMN accent_color TEXT")
    # Customizable win/loss colors - the same NULL-means-default
    # convention as accent_color above, but for the green/red pair used
    # everywhere a stat tile, chart marker, or bar needs to show a gain
    # vs a loss (see charting.py's GOOD_COLOR/CRITICAL_COLOR/
    # win_loss_color()).
    if not _column_exists(cur, "ui_settings", "good_color"):
        cur.execute("ALTER TABLE ui_settings ADD COLUMN good_color TEXT")
    if not _column_exists(cur, "ui_settings", "critical_color"):
        cur.execute("ALTER TABLE ui_settings ADD COLUMN critical_color TEXT")
    # Custom text for the top nav bar's page buttons (see nav.py's
    # PAGES/render_top_nav()), keyed by each page's stable id - a page
    # missing from this dict just uses PAGES' own built-in default
    # label, the same JSONB-blob-of-named-values approach as
    # open_positions_column_widths above (there's no reason for seven
    # separate TEXT columns when this is really one related group of
    # settings).
    if not _column_exists(cur, "ui_settings", "nav_labels"):
        cur.execute("ALTER TABLE ui_settings ADD COLUMN nav_labels JSONB NOT NULL DEFAULT '{}'")
    # One general, not-tied-to-any-ticker journal entry per day - shown
    # as the first step of the guided Journal Session (see
    # pages/2_Shortlist.py's render_journal_session()) before it moves
    # into reviewing individual tickers, and again on the Daily Report's
    # cover page (see daily_report.py's build_report_pdf()) under
    # "Today's Thoughts."
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_journal_notes (
            entry_date DATE PRIMARY KEY,
            notes TEXT NOT NULL
        )
    """)
    # The guided Journal Session's progress (see pages/2_Shortlist.py's
    # render_journal_session()) - which tickers were in the queue and how
    # far you'd gotten - saved here (not just st.session_state) so
    # closing the tab, or Streamlit Cloud putting the app to sleep from
    # inactivity, doesn't lose your place partway through a session.
    # `queue` stores plain {"symbol", "source"} pairs, not the full
    # entry_point/position data - that's always re-derived fresh from
    # the live positions/watchlist on resume (see
    # pages/2_Shortlist.py's build_journal_queue()).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS journal_session_progress (
            id INTEGER PRIMARY KEY DEFAULT 1,
            queue JSONB NOT NULL,
            current_index INTEGER NOT NULL,
            started_at TIMESTAMP NOT NULL DEFAULT NOW(),
            CONSTRAINT single_row CHECK (id = 1)
        )
    """)
    # A persistent (not just st.cache_data - see charting.fetch_history())
    # cache of each tracked symbol's daily price history, one row per
    # symbol. Warmed shortly after market close by warm_price_cache.py
    # (a scheduled job, separate from and earlier than nightly_archive.py's
    # own near-midnight run - see that script's own docstring for why) and
    # immediately whenever a new ticker is added to a watchlist (see
    # pages/2_Shortlist.py) - so the FIRST time a ticker's chart is
    # actually opened each day, often during a Journal Session, doesn't
    # pay for a live Yahoo Finance fetch. `history` stores parallel
    # arrays (dates/open/high/low/close/volume), not a DataFrame directly -
    # trivial to rebuild one from, and keeps this a plain JSON blob.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS price_cache (
            symbol TEXT PRIMARY KEY,
            history JSONB NOT NULL,
            fetched_for_date DATE NOT NULL
        )
    """)
    # A persistent cache of each tracked symbol's next earnings date,
    # warmed by the same once-a-day job as price_cache above (see
    # warm_price_cache.py/charting.warm_earnings_cache_for_symbol()).
    # Feeds the Journal Session's "earnings within 10 days" badge (see
    # charting.build_figure()) with a plain date-math check instead of
    # a live Yahoo Finance call during the session itself.
    # `next_earnings_date` is NULL when Yahoo Finance has no known
    # upcoming date for the symbol - that correctly means "no badge"
    # downstream, not "not cached yet" (see get_cached_next_earnings_date()).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS earnings_cache (
            symbol TEXT PRIMARY KEY,
            next_earnings_date DATE,
            fetched_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)
    # A Trade Review Report: one batch of CLOSED trades reviewed together
    # in one guided session (see pages/1_Trade_Analyzer.py's Review
    # Session) - `range_start`/`range_end` are just the date-range filter
    # the session was started with, for display; `sent_at` mirrors
    # daily_reports.generated_at (see get_review_report_sent_status()/
    # mark_review_report_sent() below), NULL until the PDF's actually
    # been generated and emailed.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trade_review_reports (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMP NOT NULL,
            range_start DATE,
            range_end DATE,
            sent_at TIMESTAMP
        )
    """)
    # A journal entry before the first trade ("how do you feel about
    # this session, what are your predictions?") and one after the
    # last ("Reflections") - see render_review_session()'s intro/outro
    # screens. NULL means "not written yet", which is exactly the
    # signal that function uses to decide whether to show that prompt
    # at all (so resuming a session, or re-opening a finished report
    # in Past Review Reports, doesn't ask again).
    if not _column_exists(cur, "trade_review_reports", "predictions_notes"):
        cur.execute("ALTER TABLE trade_review_reports ADD COLUMN predictions_notes TEXT")
    if not _column_exists(cur, "trade_review_reports", "reflections_notes"):
        cur.execute("ALTER TABLE trade_review_reports ADD COLUMN reflections_notes TEXT")
    # Notes written on a ticker's OVERVIEW chart (the all-trades-on-one-
    # chart stop shown before that ticker's first trade - see
    # render_review_session()): one row per (report, ticker). Belongs to
    # the report itself, so it goes away with it (ON DELETE CASCADE).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS review_overview_notes (
            report_id INTEGER NOT NULL REFERENCES trade_review_reports(id) ON DELETE CASCADE,
            symbol TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            saved_at TIMESTAMP NOT NULL,
            PRIMARY KEY (report_id, symbol)
        )
    """)
    # One reviewed trade within a report. Deliberately NOT a foreign key
    # into `trades.id` - rebuild_trades() (run after every import) does a
    # full DELETE + re-insert of that whole table, regenerating fresh
    # ids every time, so an id saved here today could point at a
    # completely different trade (or nothing) after the next import. The
    # natural fields below (symbol/entry_date/exit_date/direction) are
    # exactly what rebuild_trades() recomputes identically from the same
    # transaction history, so they stay valid across a rebuild the same
    # way logbook_entries staying keyed by (symbol, entry_date) does.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trade_reviews (
            id SERIAL PRIMARY KEY,
            report_id INTEGER NOT NULL REFERENCES trade_review_reports(id) ON DELETE CASCADE,
            symbol TEXT NOT NULL,
            entry_date DATE NOT NULL,
            exit_date DATE NOT NULL,
            direction TEXT NOT NULL,
            notes TEXT,
            reviewed_at TIMESTAMP NOT NULL
        )
    """)
    # The trade's own numbers, saved alongside the review rather than
    # re-looked-up later - lets the Trade Review Report PDF and the
    # Logbook's Trade Reviews section show entry/exit price, shares,
    # P/L, and days held (see analyze_trades.trade_stats()) without
    # depending on database.get_trades() still having a matching row
    # later (rebuild_trades() could have changed things since).
    if not _column_exists(cur, "trade_reviews", "buy_price"):
        cur.execute("ALTER TABLE trade_reviews ADD COLUMN buy_price DOUBLE PRECISION")
    if not _column_exists(cur, "trade_reviews", "sell_price"):
        cur.execute("ALTER TABLE trade_reviews ADD COLUMN sell_price DOUBLE PRECISION")
    if not _column_exists(cur, "trade_reviews", "quantity"):
        cur.execute("ALTER TABLE trade_reviews ADD COLUMN quantity DOUBLE PRECISION")
    if not _column_exists(cur, "trade_reviews", "profit_loss"):
        cur.execute("ALTER TABLE trade_reviews ADD COLUMN profit_loss DOUBLE PRECISION")
    # Which bucket(s) this trade falls into (see pages/1_Trade_Analyzer.py's
    # TRADE_REVIEW_TAGS) - a trade can have more than one ("Emotional
    # Buy/Sell" AND "Panic Sell" are both true of the same trade), so
    # this is a JSONB list of strings, not a single column.
    if not _column_exists(cur, "trade_reviews", "tags"):
        cur.execute("ALTER TABLE trade_reviews ADD COLUMN tags JSONB NOT NULL DEFAULT '[]'")
    # A chart snapshot captured during a trade's review, at whichever
    # timeframe was on screen when "Save this timeframe" was clicked -
    # one trade can have several (Hourly, Daily, Weekly, ...), which is
    # why this is its own one-row-per-image table rather than a single
    # column, the same "many rows per parent" shape chart_drawings
    # already uses instead of a JSON blob.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trade_review_snapshots (
            id SERIAL PRIMARY KEY,
            review_id INTEGER NOT NULL REFERENCES trade_reviews(id) ON DELETE CASCADE,
            timeframe TEXT NOT NULL,
            chart_image BYTEA NOT NULL
        )
    """)
    # The guided Review Session's progress - same idea and shape as
    # journal_session_progress above, just for a queue of closed trades
    # instead of positions/watchlist tickers. `queue` stores each
    # trade's natural-key fields (symbol/entry_date/exit_date/direction),
    # for the same rebuild_trades()-stability reason trade_reviews above
    # doesn't use a trades.id foreign key.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trade_review_session_progress (
            id INTEGER PRIMARY KEY DEFAULT 1,
            report_id INTEGER NOT NULL,
            queue JSONB NOT NULL,
            current_index INTEGER NOT NULL,
            CONSTRAINT single_row CHECK (id = 1)
        )
    """)
    # One row per month a "review last month's trades" reminder email
    # was sent for (month_start = that month's 1st) - so re-running the
    # scheduled job, or triggering it by hand, never sends the same
    # month's reminder twice. See monthly_review.py.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS monthly_review_reminders (
            month_start DATE PRIMARY KEY,
            sent_at TIMESTAMP NOT NULL
        )
    """)
    conn.commit()


# --- Accounts ------------------------------------------------------------
# A page's account selector (see nav.py) is one of three things, passed
# as `account` to the read functions below:
#   None        -> every account combined ("All accounts")
#   UNASSIGNED  -> only rows with no account recorded
#   "<number>"  -> one specific account's own rows
UNASSIGNED = "__unassigned__"


def _account_clause(account, column="account"):
    """SQL fragment (+ params) restricting a query to `account` - see the
    None/UNASSIGNED/number convention above. Meant to be appended after
    an existing WHERE condition (it starts with " AND ")."""
    if account is None:
        return "", ()
    if account == UNASSIGNED:
        return f" AND {column} IS NULL", ()
    return f" AND {column} = %s", (account,)


def account_for_trade(trade):
    """The `account` argument that selects exactly this trade's own
    account (see the convention above) - for looking up that account's
    Jan 1 balance when computing a trade's % of account."""
    return trade.get("account") or UNASSIGNED


def get_accounts(conn):
    """Every known account as [{"number", "name"}], by name."""
    cur = conn.cursor()
    cur.execute("SELECT account_number, name FROM accounts ORDER BY name, account_number")
    return [{"number": r[0], "name": r[1]} for r in cur.fetchall()]


def register_account(conn, number, name):
    """Remembers an account seen in an import - the first name seen
    sticks, so a rename on the Settings page survives later imports."""
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO accounts (account_number, name) VALUES (%s, %s) ON CONFLICT (account_number) DO NOTHING",
        (number, name or number),
    )
    conn.commit()


def rename_account(conn, number, name):
    cur = conn.cursor()
    cur.execute("UPDATE accounts SET name = %s WHERE account_number = %s", (name, number))
    conn.commit()


def has_unassigned_transactions(conn):
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM transactions WHERE account IS NULL LIMIT 1")
    return cur.fetchone() is not None


def get_account_choices(conn):
    """The account selector's options as [(value, label)] - "All
    accounts" first (value None), then each known account, then
    "Unassigned" only while some transactions still have no account.
    With no accounts known yet (no multi-account import so far) this is
    just "All accounts", so the selector can be hidden entirely."""
    choices = [(None, "All accounts")]
    choices += [(a["number"], a["name"]) for a in get_accounts(conn)]
    if has_unassigned_transactions(conn) and len(choices) > 1:
        choices.append((UNASSIGNED, "Unassigned"))
    return choices


def _insert_transactions(conn, transactions, stats=None):
    """
    Adds any of these normalized transaction dicts ({"date", "symbol",
    "action", "price", "quantity", "source"} - see analyze_trades.load_
    transactions()) that aren't already stored. Shared by every import
    path (CSV upload, SnapTrade sync) so there's exactly one place
    that knows how a transaction gets deduplicated and inserted.

    A row gets skipped as a duplicate two ways:
      1. The `UNIQUE` constraint on the transactions table (set up in
         init_db above) catches an EXACT match on date/symbol/action/
         price/quantity, via "ON CONFLICT DO NOTHING" below.
      2. The SELECT check just above that: SnapTrade's API reports MORE
         decimal precision than a plain Fidelity/Schwab CSV export does
         for the SAME real fill - e.g. "239.63" from a CSV vs
         "239.6296" from SnapTrade - close enough to defeat #1's exact
         match, and would otherwise double-count that trade (inflating
         a position's share count) every time it shows up from a
         second source. So a row is ALSO treated as a duplicate when an
         existing row involving SnapTrade on either side already
         matches on date/symbol/action/quantity and its price is within
         a cent (or 0.2%, whichever is bigger, for pricier stocks).

    That fuzzy price check in #2 is deliberately narrow - SnapTrade
    specifically, not just "any two different sources" - see
    same_fill() below. Two broader (and both wrong) versions of this
    check have each caused REAL data loss in production, in opposite
    directions:
      - Too broad (comparing ANY mismatched sources, including a
        legacy None-source row against a plain "csv" one): two
        GENUINELY SEPARATE fills from the same multi-part order (e.g. a
        750-share sell that filled in 4 pieces, two of them
        coincidentally both 100 shares a few cents apart) got merged -
        a fresh CSV re-import of a real missing fill was silently
        rejected as "already have this one," permanently losing that
        fill's own P/L (confirmed for real: CON, a 100-share fill at
        $31.96 dropped as a false match against an unrelated 100-share
        fill at $31.98 from the same order).
      - Too narrow (requiring BOTH sources to be truthy/known before
        allowing the tolerance at all): a legacy pre-source-column row
        (source=None) re-synced later via SnapTrade never counted as
        "different enough" to get the tolerance, so 46 real SnapTrade-
        vs-legacy duplicates went uncaught and inflated open positions
        (see this project's own commit history around both fixes).
      - Also too narrow, in a different way (fixed alongside): requiring
        a bit-for-bit exact price match for the non-SnapTrade case
        above rejected a legacy row's occasional extra digit of raw
        precision (e.g. "1250.775") against a fresh CSV re-import's
        cleanly-rounded cent price ("1250.78") for the SAME real fill -
        confirmed for real (SNDK, AMRX), each inflating a phantom open
        position by the fill's full share count. Now compared at cent
        precision (round to 2 decimals) instead of exact equality.
      - A fourth gap, same root cause as the SnapTrade-precision one
        above: SnapTrade's synced action is always plain "BUY"/"SELL",
        never "SELL_SHORT" (its feed doesn't expose that distinction
        for this account - see snaptrade_sync.py), so a real short sale
        already correctly recorded as SELL_SHORT (from a CSV import or
        legacy row) got a mislabeled SnapTrade "SELL" duplicate that
        same_fill()'s exact-action requirement couldn't recognize as
        the same fill. Confirmed for real (NBIS: 4 duplicated rows).
        Now allowed to match across that specific action pair, but only
        when SnapTrade is involved - see same_fill() below.
    The actual right line: the tolerance is ONLY ever needed because of
    SnapTrade's own extra precision, so it should only fire when
    SnapTrade is actually one of the two sources being compared - a CSV
    import and a legacy (None) row are BOTH CSV-precision data, so two
    of those reporting the same real fill would carry the same price to
    the cent, even if a stray extra decimal digit differs.

    Since a CSV export always contains your FULL history, and a
    SnapTrade sync re-fetches a recent overlapping window every time
    (see snaptrade_sync.py), both of these together are what let
    either source run repeatedly, or alongside the other, without
    creating duplicates.

    Does the fuzzy dedup check (#2 above) once in Python against every
    existing row, instead of one SELECT per candidate row, then adds
    every genuinely-new row in a single batched INSERT - a full-history
    CSV or a year-wide SnapTrade sync used to mean two round-trips to
    Neon PER transaction; this is two round-trips total. The exact-match
    UNIQUE constraint (#1 above) is kept as an "ON CONFLICT DO NOTHING"
    backstop on the batched insert, for the unlikely case something else
    wrote the same exact row between this function's read and write.

    ACCOUNTS: each transaction dict may carry an "account" (the broker's
    account number) or None for "unknown". Two rows are only the same
    fill if their accounts agree - or either one is None, which matches
    anything. That wildcard is what lets a re-import CLAIM old
    unassigned rows: when an incoming row with a real account matches
    an existing unassigned row, that row is updated to the account
    instead of being skipped (counted in stats["adopted"] if a `stats`
    dict is passed in). The same fill in two DIFFERENT accounts is
    correctly kept as two rows.

    Returns how many new rows were actually added.
    """
    cur = conn.cursor()
    cur.execute("SELECT date, symbol, action, price, quantity, source, account, id FROM transactions")
    existing = [
        {"date": row[0], "symbol": row[1], "action": row[2], "price": row[3],
         "quantity": row[4], "source": row[5], "account": row[6], "id": row[7]}
        for row in cur.fetchall()
    ]

    def as_date(d):
        # `existing` (straight from Postgres) holds plain `date`
        # objects; `t`/`to_insert` (straight from the CSV/SnapTrade
        # loaders) hold `datetime`s - a datetime and a date on the same
        # calendar day compare UNEQUAL with plain `==`, so both sides
        # have to be normalized the same way before comparing.
        return d.date() if isinstance(d, datetime) else d

    def same_fill(t, e):
        t_date = as_date(t["date"])
        if as_date(e["date"]) != t_date or e["symbol"] != t["symbol"] or e["quantity"] != t["quantity"]:
            return False
        # Different known accounts are never the same fill (None =
        # unknown, matches either) - see this function's ACCOUNTS note.
        if t.get("account") is not None and e["account"] is not None and t["account"] != e["account"]:
            return False

        involves_snaptrade = "snaptrade" in (t["source"], e["source"])

        if e["action"] != t["action"]:
            # SnapTrade's synced action is always plain "BUY"/"SELL" -
            # it has no way to tell us a sell was actually a short-sale
            # open (see snaptrade_sync.py's fetch_activities() docstring
            # for why - this account's feed doesn't expose that). A CSV
            # import or legacy row DOES know this (see analyze_trades.
            # load_transactions()'s "SOLD SHORT SALE" detection), so a
            # SnapTrade "SELL" landing on the same date/symbol/quantity/
            # price as an existing "SELL_SHORT" from one of those is the
            # SAME real short sale, just mislabeled - not a separate
            # transaction. Confirmed for real (NBIS): 4 SnapTrade rows
            # duplicated 4 already-correct SELL_SHORT rows this way.
            # Restricted to SnapTrade specifically (not any two
            # mismatched actions) so a genuinely different real SELL and
            # SELL_SHORT that happen to share date/symbol/quantity/price
            # between two CSV/legacy rows still stay separate.
            if not (involves_snaptrade and {t["action"], e["action"]} == {"SELL", "SELL_SHORT"}):
                return False

        # The fuzzy price tolerance below exists for exactly ONE reason:
        # SnapTrade's API reports more decimal precision than a plain
        # Fidelity/Schwab CSV export does for the SAME real execution
        # (e.g. "239.6296" vs a CSV's "239.63") - see this function's
        # own module docstring. A CSV import and a legacy pre-source-
        # column row are BOTH CSV-precision data (the legacy rows ARE
        # old CSV imports, just from before this column existed), so
        # two of THOSE reporting the same real fill would carry the
        # identical price, not just a close one. Only reach for the
        # tolerance when SnapTrade is actually one of the two sources -
        # confirmed the hard way: treating ANY source mismatch
        # (including None vs "csv") as "maybe the same fill, allow a
        # few cents" wrongly merged two GENUINELY SEPARATE fills from a
        # multi-part order (a 750-share sell that filled in 4 pieces,
        # two of them coincidentally both 100 shares a few cents apart)
        # - a fresh CSV re-import of the missing 4th fill got silently
        # rejected as "already have this one," permanently losing that
        # fill's own P/L, because it happened to land within a few
        # cents of an unrelated EXISTING 100-share fill from the same
        # order.
        if t["source"] == e["source"] or not involves_snaptrade:
            # Not a bit-for-bit comparison: a legacy (source=None) row
            # sometimes carries an extra digit or two of raw precision
            # (e.g. an averaged fill price like "1250.775" or "17.9327")
            # that a fresh CSV export - always quoted to the cent -
            # rounds cleanly ("1250.78", "17.93"). Confirmed for real
            # (SNDK, AMRX): the SAME 100-share fill, reported once as a
            # legacy row and once via a fresh CSV re-import, failed this
            # exact-match check by less than a cent and got double-
            # counted as a phantom open position. Comparing at cent
            # precision (what a broker actually quotes prices at) still
            # keeps genuinely separate fills apart - the CON case this
            # exact-match branch exists to protect (two real fills at
            # $31.96 and $31.98) differ by a whole 2 cents, which
            # survives rounding either way.
            #
            # Also accept a difference of up to half a cent: rounding
            # each side to cents separately can split a half-cent tie
            # the wrong way (a legacy 55.095 rounds to 55.09 while the
            # CSV's 55.10 stays 55.10 - confirmed for real, ACMR, which
            # left a phantom duplicate open position). Two genuinely
            # separate fills still differ by at least a whole cent.
            return round(e["price"], 2) == round(t["price"], 2) or abs(e["price"] - t["price"]) <= 0.0051

        return abs(e["price"] - t["price"]) <= max(0.01, e["price"] * 0.002)

    def is_duplicate(t, others):
        return any(same_fill(t, e) for e in others)

    to_insert = []
    adoptions = []
    for t in transactions:
        # Checked against `existing` AND every row already accepted
        # earlier in THIS SAME batch - a CSV/sync response can itself
        # contain near-duplicates of a row it also contains, and the
        # original per-row loop caught that too (each INSERT was
        # visible to the next row's SELECT within the same open,
        # not-yet-committed transaction).
        match = next((e for e in existing if same_fill(t, e)), None)
        if match is not None:
            # Already stored - but if the stored copy has no account yet
            # and this one does, claim it for that account (once: the
            # in-memory copy is updated so a later row can't re-claim it).
            if match["account"] is None and t.get("account") is not None:
                adoptions.append((t["account"], match["id"]))
                match["account"] = t["account"]
            continue
        if is_duplicate(t, to_insert):
            continue
        to_insert.append(t)

    if adoptions:
        cur.executemany("UPDATE transactions SET account = %s WHERE id = %s", adoptions)
        conn.commit()
    if stats is not None:
        stats["adopted"] = len(adoptions)

    if not to_insert:
        return 0

    inserted = execute_values(
        cur,
        """
        INSERT INTO transactions (date, symbol, action, price, quantity, source, account)
        VALUES %s
        ON CONFLICT DO NOTHING
        RETURNING id
        """,
        # The full datetime, not t["date"].date() - transactions.date is
        # a TIMESTAMP now (see init_db()'s migration note) specifically
        # so a SnapTrade-sourced row's real execution time-of-day
        # survives being stored, not just its calendar date.
        [(t["date"], t["symbol"], t["action"], t["price"], t["quantity"], t["source"], t.get("account"))
         for t in to_insert],
        fetch=True,
    )
    conn.commit()
    return len(inserted)


def import_transactions(conn, csv_path, stats=None):
    """
    Reads every buy/sell (and short-sale) row out of the CSV and adds
    any that aren't already stored. Auto-detects whether the file is a
    Fidelity or Schwab export (see analyze_trades.detect_csv_source())
    and calls the matching parser - you never have to say which one it
    is, just drop the file in.

    Returns how many new rows were actually added.
    """
    source = detect_csv_source(csv_path)
    transactions = load_transactions_schwab(csv_path) if source == "schwab" else load_transactions(csv_path)
    deposits = load_deposits(csv_path) if source != "schwab" else []
    if stats is not None:
        stats["deposits"] = _insert_deposits_from_csv(conn, deposits)
    # Remember every account this file mentions (Fidelity multi-account
    # exports only - see load_transactions()).
    for number, name in {(t["account"], t.get("account_name")) for t in transactions if t.get("account")}:
        register_account(conn, number, name)
    return _insert_transactions(conn, transactions, stats)


def _insert_deposits_from_csv(conn, deposits):
    """
    Adds the wire/electronic transfers found in an export (see
    analyze_trades.load_deposits()) to the deposits table, skipping any
    that's already there for the same account, date and amount - so
    re-importing overlapping files never double-counts a deposit.
    Returns how many were added.
    """
    cur = conn.cursor()
    cur.execute("SELECT deposit_date, amount, account FROM deposits")
    existing = {(r[0], round(r[1], 2), r[2]) for r in cur.fetchall()}
    added = 0
    for d in deposits:
        if d["account"]:
            register_account(conn, d["account"], d["account_name"])
        key = (d["date"], round(d["amount"], 2), d["account"])
        if key in existing:
            continue
        cur.execute(
            "INSERT INTO deposits (deposit_date, amount, account) VALUES (%s, %s, %s)",
            (d["date"], d["amount"], d["account"]),
        )
        existing.add(key)
        added += 1
    conn.commit()
    return added


def import_transactions_snaptrade(conn, start_date, end_date):
    """
    Pulls activity from your connected Fidelity account (via
    snaptrade_sync.py) for the given date range and adds any
    transactions that aren't already stored - the SnapTrade
    equivalent of import_transactions() above, sharing the same
    dedup-safe insert. See pages/5_Settings.py (manual "Sync
    Now") and snaptrade_daily_sync.py (the automatic daily version)
    for where this gets called from.

    Returns how many new rows were actually added.
    """
    transactions = snaptrade_sync.fetch_activities(start_date, end_date)
    # SnapTrade reports its own account number; only trust it if it
    # matches an account an import already registered (the wildcard
    # None otherwise - see _insert_transactions()'s ACCOUNTS note - so a
    # differently-formatted number can't create phantom duplicates).
    known = {a["number"] for a in get_accounts(conn)}
    for t in transactions:
        if t.get("account") not in known:
            t["account"] = None
    return _insert_transactions(conn, transactions)


def record_csv_upload(conn, when):
    """
    Shifts the "new trades since your last upload" window forward -
    called once, right after a successful CSV import (see
    ui.render_csv_import_widget()). The OLD cutoff becomes
    previous_cutoff_id (what get_new_trades_since_last_upload() below
    compares against), and the new cutoff is every transaction that
    exists right now, including whatever this import just added - so
    only transactions added by a LATER import ever show as "new" again
    after this.

    On the very first-ever call (no row exists yet), previous_cutoff_id
    is left at 0 - transactions.id is a SERIAL starting at 1, so 0 can
    never be a real transaction id, making it a safe permanent sentinel
    for "no reference point yet" (see get_new_trades_since_last_upload()'s
    own handling of it) rather than needing a nullable column.
    """
    cur = conn.cursor()
    cur.execute("SELECT COALESCE(MAX(id), 0) FROM transactions")
    current_max_id = cur.fetchone()[0]
    cur.execute(
        """
        INSERT INTO csv_upload_tracking (id, uploaded_at, cutoff_id, previous_cutoff_id)
        VALUES (1, %s, %s, 0)
        ON CONFLICT (id) DO UPDATE SET
            uploaded_at = EXCLUDED.uploaded_at,
            previous_cutoff_id = csv_upload_tracking.cutoff_id,
            cutoff_id = EXCLUDED.cutoff_id
        """,
        (when, current_max_id),
    )
    conn.commit()


# How each transactions.action value reads as a plain verb - shared by
# ui.render_new_trades_since_upload() (the Journal Session's Today's
# Thoughts step) and daily_report.py's cover page, so the two places
# that turn a get_new_trades_since_last_upload() row into a sentence
# can't drift on wording (each still does its own Markdown/PDF
# rendering around this - only the verb choice is shared).
NEW_TRADE_ACTION_VERBS = {"BUY": "bought", "SELL": "sold", "SELL_SHORT": "sold short"}


def get_new_trades_since_last_upload(conn):
    """
    Every transaction (buy, sell, or short sale) added since the
    PREVIOUS CSV upload - i.e. everything that came in as part of the
    most recent one, still "unreviewed" until the next upload shifts
    the window forward again (see record_csv_upload() above). Shown on
    the Journal Session's Today's Thoughts step and the Daily Report
    cover page, so a trade taken since you last checked in doesn't get
    missed before journaling.

    Returns a list of {"date", "symbol", "action", "price"} dicts,
    oldest first - deliberately NOT quantity or a dollar total, so
    neither view reveals position size or account value, just what
    happened and when. Returns [] if nothing's ever been uploaded yet
    (no reference point to compare against), or nothing's come in since
    the window opened.

    previous_cutoff_id == 0 is treated the SAME as "no row at all" -
    both mean "no reference point yet." A real production bug this
    fixes: record_csv_upload()'s very first-ever INSERT (no existing
    row) hardcodes previous_cutoff_id to the literal 0, not NULL - so
    without this check, the very FIRST CSV upload after this feature
    ships showed every trade in the account's entire history as "new"
    (id > 0 matches every real transactions.id, which is a SERIAL
    starting at 1). Checking for 0 here means that first upload's
    already-written row self-heals the moment this fix ships, with no
    separate database cleanup needed.
    """
    cur = conn.cursor()
    cur.execute("SELECT previous_cutoff_id FROM csv_upload_tracking WHERE id = 1")
    row = cur.fetchone()
    if row is None or row[0] == 0:
        return []
    previous_cutoff_id = row[0]
    cur.execute(
        "SELECT date, symbol, action, price FROM transactions WHERE id > %s ORDER BY date, id",
        (previous_cutoff_id,),
    )
    return [{"date": r[0], "symbol": r[1], "action": r[2], "price": r[3]} for r in cur.fetchall()]


def clear_trade_cache():
    """
    Clears the cached get_trades()/get_open_positions() reads (see
    their own docstrings for why they're cached). Called right after
    rebuild_trades() below so the current session sees newly-imported
    trades immediately instead of waiting out the cache's TTL - the
    same clear-on-write pattern nav.clear_background_cache() already
    uses for the background image cache.
    """
    get_trades.clear()
    get_open_positions.clear()


def _load_transactions_by_account(cur, account=None):
    """Every transaction (restricted to `account` - see the None/
    UNASSIGNED/number convention near get_accounts()), grouped as
    {account_number_or_None: [transaction dicts]} so each account can be
    matched on its own."""
    clause, params = _account_clause(account)
    cur.execute(
        f"SELECT date, symbol, action, price, quantity, account FROM transactions WHERE TRUE{clause}",
        params,
    )
    grouped = {}
    for row in cur.fetchall():
        grouped.setdefault(row[5], []).append({
            "date": row[0], "symbol": row[1], "action": row[2], "price": row[3], "quantity": row[4],
        })
    return grouped


def rebuild_trades(conn):
    """
    Recalculates the entire `trades` table from scratch, using every
    row currently in `transactions`.

    This reuses match_trades_lifo() from analyze_trades.py (the same
    LIFO buy/sell matching logic the other scripts use), so a "trade"
    here means exactly the same thing everywhere else in this project.
    Options contracts (tickers starting with "-") are left out, since
    this tracker is for stock trades only.

    We don't try to only add "new" trades here - we just clear the
    table and write the fresh results every time. That's simpler than
    figuring out which trades changed, and since this table is derived
    entirely from `transactions` (which IS carefully deduplicated),
    the result is always correct.

    Returns how many trades were computed.
    """
    cur = conn.cursor()
    # `date` is a real datetime already (see init_db()'s DATE->TIMESTAMP
    # migration note) - no need to reconstruct one the way this used to
    # when the column only ever held a plain date, since that would
    # silently flatten a SnapTrade-sourced row's real time-of-day back
    # to midnight right before match_trades_lifo() ever saw it.
    stock_trades = []
    for account, transactions in _load_transactions_by_account(cur).items():
        # Matched separately within each account - a buy in one account
        # must never be consumed by a sell in another.
        closed_trades, _open_long_lots, _open_short_lots = match_trades_lifo(transactions)
        for t in closed_trades:
            if not t["symbol"].strip().startswith("-"):
                t["account"] = account
                stock_trades.append(t)

    cur.execute("DELETE FROM trades")
    cur.executemany(
        """
        INSERT INTO trades (symbol, entry_date, buy_price, quantity, exit_date, sell_price, profit_loss, direction, account)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            (
                t["symbol"],
                t["entry_date"],
                t["buy_price"],
                t["quantity"],
                t["date"],
                t["sell_price"],
                t["profit_loss"],
                t["direction"],
                t["account"],
            )
            for t in stock_trades
        ],
    )
    conn.commit()
    clear_trade_cache()

    return len(stock_trades)


@st.cache_data(ttl=60, show_spinner=False)
def get_trades(_conn, account=None):
    """
    Returns every completed trade from the `trades` table, oldest
    first, in the same dictionary shape build_trade_tracker.py and
    dashboard.py already expect.

    Cached (see clear_trade_cache()) - this and get_open_positions()
    below were the two most expensive reads in the app, each re-run on
    every single Streamlit rerun (any widget click, not just an actual
    data change) by several pages at once. `_conn` (leading underscore)
    tells st.cache_data to key the cache on nothing but the function's
    other arguments - there are none here, so effectively one shared
    cache entry for the whole process - rather than trying to hash the
    connection object itself, which it can't do anyway. `account`, though,
    IS part of the cache key (None = every account, UNASSIGNED, or one
    account number - see get_accounts()), so each view caches separately.
    """
    clause, params = _account_clause(account)
    cur = _conn.cursor()
    cur.execute(f"""
        SELECT symbol, entry_date, buy_price, quantity, exit_date, sell_price, profit_loss, direction, account
        FROM trades
        WHERE TRUE{clause}
        ORDER BY entry_date
    """, params)

    # entry_date/exit_date come back as real datetimes already (see
    # init_db()'s DATE->TIMESTAMP migration note) - reconstructing them
    # via datetime.combine(row, datetime.min.time()) the way this used
    # to would silently flatten a SnapTrade-sourced trade's real
    # execution time back to midnight on every single read.
    return [
        {
            "symbol": row[0],
            "entry_date": row[1],
            "buy_price": row[2],
            "quantity": row[3],
            "date": row[4],
            "sell_price": row[5],
            "profit_loss": row[6],
            "direction": row[7],
            "account": row[8],
        }
        for row in cur.fetchall()
    ]


def _aggregate_open_lots(open_lots, direction, account=None):
    """
    Turns match_trades_lifo()'s per-symbol list of still-open lots into
    one row per symbol (total shares, a quantity-weighted average
    price, and the earliest entry date among them), tagged with
    `direction` ("LONG" or "SHORT") - shared by get_open_positions()
    for both its long and short lots, since the aggregation math is
    identical for either.
    """
    positions = []
    for symbol, lots in open_lots.items():
        if not lots or symbol.strip().startswith("-"):
            continue  # no open shares, or an options contract (not tracked here)
        total_quantity = sum(lot["quantity"] for lot in lots)
        total_cost = sum(lot["quantity"] * lot["price"] for lot in lots)
        positions.append({
            "symbol": symbol,
            "direction": direction,
            "quantity": total_quantity,
            "avg_price": total_cost / total_quantity,
            "entry_date": min(lot["date"] for lot in lots),
            "account": account,
        })
    return positions


def _merge_positions_across_accounts(positions):
    """
    The "All accounts" view: the same symbol/direction held in several
    accounts becomes ONE row (shares summed, quantity-weighted average
    price, earliest entry date) - so everything downstream that keys on
    a symbol (stops, the Shortlist queue, ...) keeps working unchanged.
    `account` on a merged row is the single account if only one holds
    it, else None.
    """
    merged = {}
    for p in positions:
        key = (p["symbol"], p["direction"])
        if key not in merged:
            merged[key] = dict(p)
            continue
        m = merged[key]
        total_quantity = m["quantity"] + p["quantity"]
        m["avg_price"] = (m["avg_price"] * m["quantity"] + p["avg_price"] * p["quantity"]) / total_quantity
        m["quantity"] = total_quantity
        m["entry_date"] = min(m["entry_date"], p["entry_date"])
        if m["account"] != p["account"]:
            m["account"] = None
    return list(merged.values())


@st.cache_data(ttl=60, show_spinner=False)
def get_open_positions(_conn, account=None):
    """
    Returns currently-open positions (bought but not yet sold, or sold
    short but not yet covered), computed fresh from match_trades_lifo()'s
    open lots - the other side of the same FIFO matching that produces
    `trades`. This is derived data, not something separately tracked, so
    it's always consistent with whatever is currently in `transactions` -
    no separate "position opened" event needs to be recorded anywhere.

    One row per symbol per direction (see _aggregate_open_lots() above) -
    a symbol could in principle appear twice, once "LONG" and once
    "SHORT", if it somehow has both open at once; they aren't netted
    against each other. Sorted oldest entry first.

    Cached (see get_trades() above for why, and clear_trade_cache()
    below for how it's kept fresh after an import).

    `account` (None = all accounts combined, UNASSIGNED, or one account
    number) - each account is matched on its own; the combined view then
    merges a symbol held in several accounts into one row (see
    _merge_positions_across_accounts()).
    """
    # `date` is a real datetime already - see rebuild_trades()'s own
    # note on this same pattern for why no datetime.combine() is needed
    # (or wanted) here anymore.
    positions = []
    for acct, transactions in _load_transactions_by_account(_conn.cursor(), account).items():
        _closed_trades, open_long_lots, open_short_lots = match_trades_lifo(transactions)
        positions += (
            _aggregate_open_lots(open_long_lots, "LONG", acct)
            + _aggregate_open_lots(open_short_lots, "SHORT", acct)
        )

    if account is None:
        positions = _merge_positions_across_accounts(positions)

    return sorted(positions, key=lambda p: p["entry_date"])


def upsert_logbook_entry(conn, symbol, entry_date, notes=None):
    """
    Adds or updates one day's journal-notes row for a symbol. Only the
    fields actually passed in get overwritten - COALESCE keeps whatever
    was already stored for anything left as None (e.g. a plan saved
    earlier by save_journal_plan()).
    """
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO logbook_entries (symbol, entry_date, notes)
        VALUES (%s, %s, %s)
        ON CONFLICT (symbol, entry_date) DO UPDATE SET
            notes = COALESCE(EXCLUDED.notes, logbook_entries.notes)
        """,
        (symbol, entry_date, notes),
    )
    conn.commit()


def save_journal_plan(conn, symbol, entry_date, plan_entry_price, plan_stop_price):
    """
    Saves (or clears) a watchlist ticker's trading plan for one day -
    unlike upsert_logbook_entry()'s notes, this
    always OVERWRITES both fields with exactly what's passed, including
    None - the same "no COALESCE" convention position_stops already
    uses (see set_stop_loss()/delete_stop_loss()), since the Plan
    Entry/Plan Stop boxes being left blank on a later save means "clear
    this plan," not "leave whatever was there before." The journal
    form's own Save action is the only caller. Creates the day's
    logbook_entries row if it doesn't exist yet - a plan can be the
    first thing saved for a ticker today, before any notes.
    """
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO logbook_entries (symbol, entry_date, plan_entry_price, plan_stop_price)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (symbol, entry_date) DO UPDATE SET
            plan_entry_price = EXCLUDED.plan_entry_price,
            plan_stop_price = EXCLUDED.plan_stop_price
        """,
        (symbol, entry_date, plan_entry_price, plan_stop_price),
    )
    conn.commit()


def get_logbook_entry(conn, symbol, entry_date):
    """Returns one day's logbook row for a symbol, or None if it doesn't exist yet."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT notes, plan_entry_price, plan_stop_price
        FROM logbook_entries WHERE symbol = %s AND entry_date = %s
        """,
        (symbol, entry_date),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return {
        "notes": row[0],
        "plan_entry_price": row[1],
        "plan_stop_price": row[2],
    }


def get_logbook_entries_for_date(conn, entry_date):
    """
    Returns every symbol's logbook row for `entry_date` as {symbol: {...}}
    (same per-entry shape as get_logbook_entry()) - one query instead of
    one per symbol. Used by daily_report.build_report_pdf(), which used
    to call get_logbook_entry() once per watchlist ticker plus once per
    open position (a real N+1 query pattern on both the "Generate & Email
    Report" button and the nightly report fallback). A symbol with
    nothing saved for this date simply won't be a key here - look it
    up with `.get(symbol)`, same None-if-missing behavior as before.
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT symbol, notes, plan_entry_price, plan_stop_price
        FROM logbook_entries WHERE entry_date = %s
        """,
        (entry_date,),
    )
    return {
        row[0]: {
            "notes": row[1],
            "plan_entry_price": row[2],
            "plan_stop_price": row[3],
        }
        for row in cur.fetchall()
    }


def get_daily_journal_note(conn, entry_date):
    """
    Returns the general "Today's Thoughts" journal entry for `entry_date`
    (see daily_journal_notes' own docstring in init_db()), or None if
    nothing's been written for that day yet. An empty string (submitted
    on purpose, with nothing typed) is NOT the same as None - it still
    counts as "handled today," so render_journal_session() won't prompt
    for it again for the rest of that day.
    """
    cur = conn.cursor()
    cur.execute("SELECT notes FROM daily_journal_notes WHERE entry_date = %s", (entry_date,))
    row = cur.fetchone()
    return row[0] if row else None


def save_daily_journal_note(conn, entry_date, notes):
    """Saves (or overwrites) the general journal entry for `entry_date` - see get_daily_journal_note()."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO daily_journal_notes (entry_date, notes)
        VALUES (%s, %s)
        ON CONFLICT (entry_date) DO UPDATE SET notes = EXCLUDED.notes
        """,
        (entry_date, notes),
    )
    conn.commit()


def get_previous_journal_date(conn, before_date):
    """
    The most recent date with a daily_journal_notes row, strictly
    before `before_date` - used by the Journal Session's Today's
    Thoughts step to know how far back to look for "what's happened
    since I last journaled" (see ui.render_since_last_journal_summary()).
    Returns None if you've never journaled before that date - there's
    no reference point yet, same "nothing to compare against" idea as
    get_new_trades_since_last_upload() before any CSV has ever been
    uploaded.

    A plain date comparison is enough here (no time-of-day needed) -
    Today's Thoughts only ever shows once per calendar day (it
    self-skips once today's row exists), so "since last journal
    session" never needs finer precision than a day.
    """
    cur = conn.cursor()
    cur.execute("SELECT MAX(entry_date) FROM daily_journal_notes WHERE entry_date < %s", (before_date,))
    return cur.fetchone()[0]


def get_watchlist(conn):
    """Returns every manually-tracked ticker across all five lists,
    oldest added first - each row says which list it belongs to."""
    cur = conn.cursor()
    cur.execute("SELECT symbol, added_at, list_id FROM watchlist ORDER BY added_at")
    return [{"symbol": row[0], "added_at": row[1], "list_id": row[2]} for row in cur.fetchall()]


def add_to_watchlist(conn, symbol, list_id=1):
    """
    Adds a ticker to one of the five watchlists, or MOVES it there if
    it's already tracked in a different one - a ticker only ever lives
    in ONE list at a time (see the UNIQUE constraint on watchlist.
    symbol), so "add to List 2" when it's already sitting in List 1
    means move it, not reject the add.

    Returns a (status, previous_list_id) pair:
      - ("added", None): a brand-new row was created.
      - ("moved", previous_list_id): it was already tracked in a
        different list and has now been moved to `list_id`.
      - ("unchanged", None): it was already exactly in `list_id` -
        nothing to do.

    `added_at` is only set on a genuinely new row, passed explicitly
    (US Eastern - see timeutil.py) instead of relying on the table's
    own DEFAULT NOW() - Postgres's NOW() reflects the database server's
    own timezone (UTC on Neon), which would make a ticker added in the
    evening show as "added" tomorrow. Moving a ticker between lists
    doesn't touch added_at - it doesn't reset how long it's been
    tracked, only which list it currently shows up in.
    """
    cur = conn.cursor()
    cur.execute("SELECT list_id FROM watchlist WHERE symbol = %s", (symbol,))
    existing = cur.fetchone()

    if existing is None:
        cur.execute(
            "INSERT INTO watchlist (symbol, list_id, added_at) VALUES (%s, %s, %s)",
            (symbol, list_id, timeutil.now_eastern()),
        )
        conn.commit()
        return "added", None

    previous_list_id = existing[0]
    if previous_list_id == list_id:
        return "unchanged", None

    cur.execute("UPDATE watchlist SET list_id = %s WHERE symbol = %s", (list_id, symbol))
    conn.commit()
    return "moved", previous_list_id


def remove_from_watchlist(conn, symbol):
    """
    Removes a ticker from whichever watchlist it's in. Its existing
    logbook_entries rows (saved notes/plans) are left untouched.
    """
    cur = conn.cursor()
    cur.execute("DELETE FROM watchlist WHERE symbol = %s", (symbol,))
    conn.commit()


def get_watchlist_names(conn):
    """
    Returns the display name of each of the five watchlists as
    {1: "List 1", ..., 5: "List 5"} - falling back to those defaults
    for any list whose name has never been edited.
    """
    cur = conn.cursor()
    cur.execute("SELECT list_id, name FROM watchlist_names")
    saved = dict(cur.fetchall())
    return {list_id: saved.get(list_id, f"List {list_id}") for list_id in range(1, 6)}


def set_watchlist_name(conn, list_id, name):
    """Saves (or updates) one watchlist's display name - same upsert
    pattern as set_stop_loss()."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO watchlist_names (list_id, name)
        VALUES (%s, %s)
        ON CONFLICT (list_id) DO UPDATE SET name = EXCLUDED.name
        """,
        (list_id, name),
    )
    conn.commit()


def get_chart_preferences(conn):
    """
    Returns the saved moving-average preference (there's only ever one,
    since this app has a single user): {"ma_text": "20,50", "ma_colors":
    {"20": "#2375f4"}, "ma_type": "SMA"}. Defaults to no moving averages
    (plain SMA) if nothing has been saved yet. `ma_type` is "SMA" (a
    plain rolling average) or "EMA" (an exponential moving average,
    which weights recent closes more heavily) - one global choice
    applied to every moving average on every chart, not a per-period
    setting, matching how ma_colors already works.
    """
    cur = conn.cursor()
    cur.execute("SELECT ma_periods, ma_colors, ma_type FROM chart_preferences WHERE id = 1")
    row = cur.fetchone()
    if row is None:
        return {"ma_text": "", "ma_colors": {}, "ma_type": "SMA"}
    return {"ma_text": row[0], "ma_colors": row[1], "ma_type": row[2]}


def save_chart_preferences(conn, ma_text, ma_colors, ma_type):
    """
    Saves the moving-average text (e.g. "20,50"), each period's color,
    and the SMA/EMA type as the one persistent chart preference -
    overwriting whatever was saved before, so the chart looks the same
    next time you open the app, on any device, until you change it again.
    """
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO chart_preferences (id, ma_periods, ma_colors, ma_type)
        VALUES (1, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            ma_periods = EXCLUDED.ma_periods,
            ma_colors = EXCLUDED.ma_colors,
            ma_type = EXCLUDED.ma_type
        """,
        (ma_text, Json({str(k): v for k, v in ma_colors.items()}), ma_type),
    )
    conn.commit()


def save_journal_session_progress(conn, queue_symbols, current_index):
    """
    Persists the guided Journal Session's progress: `queue_symbols` is a
    list of {"symbol": ..., "source": "position"/"watchlist"} pairs (the
    order the session is working through), `current_index` is how far
    into it you'd gotten. Overwrites whatever was saved before - there's
    only ever one in-progress session. Called every time the session
    advances (Save & Next, or Skip), not just at the start, so a lost
    connection partway through still resumes from the last ticker you
    actually finished, not the first one.
    """
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO journal_session_progress (id, queue, current_index)
        VALUES (1, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            queue = EXCLUDED.queue,
            current_index = EXCLUDED.current_index
        """,
        (Json(queue_symbols), current_index),
    )
    conn.commit()


def get_journal_session_progress(conn):
    """
    Returns the saved Journal Session progress as
    {"queue": [{"symbol", "source"}, ...], "current_index": N}, or None
    if there's no session in progress right now.
    """
    cur = conn.cursor()
    cur.execute("SELECT queue, current_index FROM journal_session_progress WHERE id = 1")
    row = cur.fetchone()
    if row is None:
        return None
    return {"queue": row[0], "current_index": row[1]}


def clear_journal_session_progress(conn):
    """Deletes the saved Journal Session progress - called once a
    session finishes normally (every ticker in it got journaled or
    skipped), since there's nothing left to offer to resume."""
    cur = conn.cursor()
    cur.execute("DELETE FROM journal_session_progress WHERE id = 1")
    conn.commit()


def create_review_report(conn, range_start, range_end):
    """Starts a new Trade Review Report - called once, at the moment a
    Review Session begins (see pages/1_Trade_Analyzer.py), before any
    individual trade has actually been reviewed yet. Returns the new
    report's id, which the session then threads through every
    save_trade_review() call and the resumable progress row below.
    `range_start`/`range_end` are just the date-range filter the
    session was started with - for display only, since the actual
    trades reviewed are whatever got checked off, not necessarily every
    trade in that range."""
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO trade_review_reports (created_at, range_start, range_end) VALUES (%s, %s, %s) RETURNING id",
        (timeutil.now_eastern(), range_start, range_end),
    )
    report_id = cur.fetchone()[0]
    conn.commit()
    return report_id


def save_review_predictions_notes(conn, report_id, notes):
    """Saves the Review Session's opening journal entry ("how do you
    feel about this session, what are your predictions?") - written
    once, before the first trade. See render_review_session()'s intro
    screen."""
    cur = conn.cursor()
    cur.execute(
        "UPDATE trade_review_reports SET predictions_notes = %s WHERE id = %s",
        (notes, report_id),
    )
    conn.commit()


def save_review_reflections_notes(conn, report_id, notes):
    """Saves the Review Session's closing journal entry ("Reflections") -
    written once, after the last trade. See render_review_session()'s
    outro screen."""
    cur = conn.cursor()
    cur.execute(
        "UPDATE trade_review_reports SET reflections_notes = %s WHERE id = %s",
        (notes, report_id),
    )
    conn.commit()


def save_review_overview_notes(conn, report_id, symbol, notes):
    """Saves (or replaces) the notes written on one ticker's overview
    chart in a Review Session - one row per (report, ticker), so
    writing them again after navigating back simply overwrites."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO review_overview_notes (report_id, symbol, notes, saved_at)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (report_id, symbol) DO UPDATE SET notes = EXCLUDED.notes, saved_at = EXCLUDED.saved_at
        """,
        (report_id, symbol, notes, timeutil.now_eastern()),
    )
    conn.commit()


def get_review_overview_notes(conn, report_id):
    """{symbol: notes} for every ticker overview that has non-empty
    notes in this report (see save_review_overview_notes())."""
    cur = conn.cursor()
    cur.execute(
        "SELECT symbol, notes FROM review_overview_notes WHERE report_id = %s ORDER BY saved_at",
        (report_id,),
    )
    return {symbol: notes for symbol, notes in cur.fetchall() if notes and notes.strip()}


def delete_review_report(conn, report_id):
    """Deletes a Trade Review Report and everything under it (cascades
    to its trade_reviews and their trade_review_snapshots) - used when a
    session ends with nothing actually saved (every trade in it was
    Skipped), so an empty report doesn't clutter the Past Review Reports
    list."""
    cur = conn.cursor()
    cur.execute("DELETE FROM trade_review_reports WHERE id = %s", (report_id,))
    conn.commit()


def save_trade_review(conn, report_id, trade, notes, snapshots, tags=None):
    """
    Saves one reviewed trade into a report: `trade` is a dict from
    get_trades() (its symbol/entry_date/date/direction identify WHICH
    closed trade this is - see trade_reviews' own schema comment for
    why that's natural-key fields, not a trades.id foreign key),
    `notes` is the free-text review, and `snapshots` is
    {timeframe_label: png_bytes} for whichever timeframes were captured
    with "Save this timeframe" during the review (can be empty - a note
    with no snapshots is still a valid review). `tags` is a list of
    strings from TRADE_REVIEW_TAGS (see pages/1_Trade_Analyzer.py) -
    defaults to an empty list, same as the column's own DEFAULT.

    buy_price/sell_price/quantity/profit_loss are saved too (not just
    the identifying fields) so the PDF/Logbook display (see
    analyze_trades.trade_stats()) never has to re-look-up this trade
    from database.get_trades() later - which might not even find a
    matching row anymore if trades were re-imported since.
    """
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO trade_reviews
            (report_id, symbol, entry_date, exit_date, direction, notes, reviewed_at,
             buy_price, sell_price, quantity, profit_loss, tags)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (report_id, trade["symbol"], trade["entry_date"].date(), trade["date"].date(),
         trade["direction"], notes, timeutil.now_eastern(),
         trade["buy_price"], trade["sell_price"], trade["quantity"], trade["profit_loss"],
         Json(tags or [])),
    )
    review_id = cur.fetchone()[0]
    for timeframe, chart_image in snapshots.items():
        cur.execute(
            "INSERT INTO trade_review_snapshots (review_id, timeframe, chart_image) VALUES (%s, %s, %s)",
            (review_id, timeframe, chart_image),
        )
    conn.commit()


def get_review_for_trade(conn, report_id, trade):
    """
    Returns the already-saved review for this exact trade within this
    report - {"id", "notes", "tags", "snapshots": {timeframe: bytes}} -
    or None if this trade hasn't been reviewed yet in this report.
    Matched by the same natural-key fields as trade_reviews' own schema
    (symbol/entry_date/exit_date/direction/quantity/buy_price/sell_price -
    see pages/1_Trade_Analyzer.py's _trade_key(), which this mirrors).

    Used by the Review Session when revisiting a trade via the Previous
    button or the trade-jump dropdown - lets that render prefill the
    existing notes/tags instead of a blank box, and tells the caller
    whether "Save & Next" should update this row (see
    update_trade_review() below) instead of inserting a duplicate.
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, notes, tags FROM trade_reviews
        WHERE report_id = %s AND symbol = %s AND entry_date = %s AND exit_date = %s
              AND direction = %s AND quantity = %s AND buy_price = %s AND sell_price = %s
        """,
        (report_id, trade["symbol"], trade["entry_date"].date(), trade["date"].date(),
         trade["direction"], trade["quantity"], trade["buy_price"], trade["sell_price"]),
    )
    row = cur.fetchone()
    if row is None:
        return None
    review_id, notes, tags = row
    cur.execute(
        "SELECT timeframe, chart_image FROM trade_review_snapshots WHERE review_id = %s", (review_id,))
    snapshots = {timeframe: bytes(chart_image) for timeframe, chart_image in cur.fetchall()}
    return {"id": review_id, "notes": notes, "tags": tags or [], "snapshots": snapshots}


def get_reviewed_trade_keys(conn):
    """
    Closed trades that have a saved review in ANY Review Session
    report, as (exact, loose): `exact` is a set of natural-key tuples
    (symbol, entry_date, exit_date, direction, quantity, buy_price,
    sell_price) - dates as plain date objects, numbers rounded to 6
    places so a float round-trip can't cause a false "not reviewed" -
    and `loose` is a set of (symbol, entry_date, exit_date, direction)
    for older reviews saved before the price/quantity columns existed
    (those columns are NULL on them, so they can only be matched on the
    first four fields). Never trades.id (see trade_reviews' schema
    comment for why). One query for every trade, for the trade
    table's "Journaled" column.
    """
    cur = conn.cursor()
    cur.execute(
        "SELECT symbol, entry_date, exit_date, direction, quantity, buy_price, sell_price FROM trade_reviews")
    exact, loose = set(), set()
    for r in cur.fetchall():
        if None in (r[4], r[5], r[6]):
            loose.add((r[0], r[1], r[2], r[3]))
        else:
            exact.add((r[0], r[1], r[2], r[3], round(float(r[4]), 6), round(float(r[5]), 6), round(float(r[6]), 6)))
    return exact, loose


def update_trade_review(conn, review_id, notes, new_snapshots, tags=None):
    """
    Updates an already-saved review in place, for the Review Session's
    Save & Next when revisiting a trade via Previous or the trade-jump
    dropdown (see get_review_for_trade()) - notes and tags are both
    overwritten with whatever's currently selected (even blank/empty;
    clearing a note or unchecking every tag on a re-review is a
    legitimate way to remove it, not something to silently keep the old
    value for). Any newly captured snapshot in `new_snapshots` replaces
    an existing one for that SAME timeframe (capturing "Daily" again
    means "update this snapshot", not "keep both") and adds a new row
    for any timeframe not already saved.
    """
    cur = conn.cursor()
    cur.execute(
        "UPDATE trade_reviews SET notes = %s, tags = %s, reviewed_at = %s WHERE id = %s",
        (notes, Json(tags or []), timeutil.now_eastern(), review_id),
    )
    for timeframe, chart_image in new_snapshots.items():
        cur.execute(
            "DELETE FROM trade_review_snapshots WHERE review_id = %s AND timeframe = %s",
            (review_id, timeframe),
        )
        cur.execute(
            "INSERT INTO trade_review_snapshots (review_id, timeframe, chart_image) VALUES (%s, %s, %s)",
            (review_id, timeframe, chart_image),
        )
    conn.commit()


def get_review_reports(conn):
    """Returns every Trade Review Report, newest first, as
    {"id", "created_at", "range_start", "range_end", "sent_at",
    "trade_count"} - trade_count is how many trades were actually
    reviewed and saved in it (0 shouldn't normally happen - see
    delete_review_report() - but is possible if a report was created
    and the session was abandoned before this cleanup ran)."""
    cur = conn.cursor()
    cur.execute("""
        SELECT r.id, r.created_at, r.range_start, r.range_end, r.sent_at, COUNT(tr.id)
        FROM trade_review_reports r
        LEFT JOIN trade_reviews tr ON tr.report_id = r.id
        GROUP BY r.id
        ORDER BY r.created_at DESC
    """)
    return [
        {
            "id": row[0], "created_at": row[1], "range_start": row[2],
            "range_end": row[3], "sent_at": row[4], "trade_count": row[5],
        }
        for row in cur.fetchall()
    ]


def review_balance_lookup(conn):
    """
    Returns (balance_for, portfolio_value) for turning a reviewed trade's
    numbers into "% of account" figures.

    A saved review doesn't record which brokerage account its trade was
    in, so `balance_for(review)` matches it back to its trade (by the
    same natural key used everywhere else) and returns THAT account's
    Jan 1 balance - None if that account has no balance saved yet, so the
    figure is left off rather than divided by the wrong account.
    `portfolio_value` is the combined Jan 1 balance of all real accounts.

    Until any account has its own balance saved, everything falls back to
    the single all-accounts figure. Once they do, the old single
    "Unassigned" balance is ignored - counting it too would double count
    money now tracked per account.
    """
    account_by_trade = {
        (t["symbol"], t["entry_date"].date(), t["date"].date(), t["direction"],
         round(float(t["quantity"]), 6), round(float(t["buy_price"]), 6), round(float(t["sell_price"]), 6)): t["account"]
        for t in get_trades(conn)
    }
    per_account = {a["number"]: get_account_value(conn, a["number"]) for a in get_accounts(conn)}
    per_account = {number: value for number, value in per_account.items() if value}
    portfolio_value = sum(per_account.values()) if per_account else get_account_value(conn)
    cache = {}

    def balance_for(review):
        numbers = (review["buy_price"], review["sell_price"], review["quantity"])
        if None in numbers:
            return None  # a review saved before prices were recorded
        key = (review["symbol"], review["entry_date"], review["exit_date"], review["direction"],
               round(float(review["quantity"]), 6), round(float(review["buy_price"]), 6),
               round(float(review["sell_price"]), 6))
        account = account_by_trade.get(key) or UNASSIGNED
        if account not in cache:
            own = get_account_value(conn, account)
            cache[account] = own if own else (None if per_account else portfolio_value)
        return cache[account]

    return balance_for, portfolio_value


def get_reviews_for_reports(conn, report_ids):
    """
    The reviewed trades (NO chart images - those make get_review_report()
    heavy) of several Trade Review Reports at once, as
    {report_id: [{"symbol", "entry_date", "exit_date", "direction",
    "buy_price", "sell_price", "quantity", "profit_loss"}, ...]} - for
    the rolling stats table. Reviews saved before the price/quantity
    columns existed (those are NULL) are left out, since nothing about
    them can be computed.
    """
    if not report_ids:
        return {}
    cur = conn.cursor()
    cur.execute(
        """
        SELECT report_id, symbol, entry_date, exit_date, direction, buy_price, sell_price, quantity, profit_loss
        FROM trade_reviews
        WHERE report_id = ANY(%s) AND buy_price IS NOT NULL AND sell_price IS NOT NULL
              AND quantity IS NOT NULL AND profit_loss IS NOT NULL
        ORDER BY reviewed_at
        """,
        (list(report_ids),),
    )
    grouped = {report_id: [] for report_id in report_ids}
    for r in cur.fetchall():
        grouped[r[0]].append({
            "symbol": r[1], "entry_date": r[2], "exit_date": r[3], "direction": r[4],
            "buy_price": r[5], "sell_price": r[6], "quantity": r[7], "profit_loss": r[8],
        })
    return grouped


def get_review_report(conn, report_id):
    """
    Returns one Trade Review Report's full detail:
    {"id", "created_at", "range_start", "range_end", "sent_at",
    "predictions_notes", "reflections_notes", "overview_notes": {symbol: notes},
    "reviews": [{"symbol", "entry_date", "exit_date", "direction",
    "notes", "tags", "reviewed_at", "buy_price", "sell_price", "quantity",
    "profit_loss", "snapshots": {timeframe: chart_image}}, ...]}
    or None if this report doesn't exist. Two queries (reviews, then
    every snapshot for those reviews in one batch), not one join per
    review - same "batch it, don't N+1" reasoning as
    get_logbook_entries_for_date().
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, created_at, range_start, range_end, sent_at, predictions_notes, reflections_notes
        FROM trade_review_reports WHERE id = %s
        """,
        (report_id,),
    )
    report_row = cur.fetchone()
    if report_row is None:
        return None

    cur.execute(
        """
        SELECT id, symbol, entry_date, exit_date, direction, notes, reviewed_at,
               buy_price, sell_price, quantity, profit_loss, tags
        FROM trade_reviews WHERE report_id = %s ORDER BY reviewed_at
        """,
        (report_id,),
    )
    review_rows = cur.fetchall()
    review_ids = [row[0] for row in review_rows]

    snapshots_by_review = {review_id: {} for review_id in review_ids}
    if review_ids:
        cur.execute(
            "SELECT review_id, timeframe, chart_image FROM trade_review_snapshots WHERE review_id = ANY(%s)",
            (review_ids,),
        )
        for review_id, timeframe, chart_image in cur.fetchall():
            snapshots_by_review[review_id][timeframe] = bytes(chart_image)

    return {
        "id": report_row[0], "created_at": report_row[1], "range_start": report_row[2],
        "range_end": report_row[3], "sent_at": report_row[4],
        "predictions_notes": report_row[5], "reflections_notes": report_row[6],
        "overview_notes": get_review_overview_notes(conn, report_id),
        "reviews": [
            {
                "symbol": row[1], "entry_date": row[2], "exit_date": row[3], "direction": row[4],
                "notes": row[5], "reviewed_at": row[6],
                "buy_price": row[7], "sell_price": row[8], "quantity": row[9], "profit_loss": row[10],
                "tags": row[11] or [],
                "snapshots": snapshots_by_review[row[0]],
            }
            for row in review_rows
        ],
    }


def get_review_report_sent_status(conn, report_id):
    """Returns when a Trade Review Report's PDF was generated/emailed,
    or None if it hasn't been yet - same idea as get_daily_report_status()."""
    cur = conn.cursor()
    cur.execute("SELECT sent_at FROM trade_review_reports WHERE id = %s", (report_id,))
    row = cur.fetchone()
    return row[0] if row else None


def mark_review_report_sent(conn, report_id):
    """Records that a Trade Review Report's PDF has been generated and
    emailed - same idea as mark_daily_report_generated(), just keyed by
    report id instead of a calendar date since a review report isn't
    one-per-day."""
    cur = conn.cursor()
    cur.execute(
        "UPDATE trade_review_reports SET sent_at = %s WHERE id = %s",
        (timeutil.now_eastern(), report_id),
    )
    conn.commit()


def save_review_session_progress(conn, report_id, queue, current_index):
    """Persists the guided Review Session's progress - same shape and
    purpose as save_journal_session_progress(), just for a queue of
    closed trades. `queue` is a list of {"symbol", "entry_date",
    "exit_date", "direction"} dicts (a trade's natural-key fields, not
    a trades.id - see trade_reviews' own schema comment for why),
    `current_index` is how far into it you'd gotten."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO trade_review_session_progress (id, report_id, queue, current_index)
        VALUES (1, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            report_id = EXCLUDED.report_id,
            queue = EXCLUDED.queue,
            current_index = EXCLUDED.current_index
        """,
        (report_id, Json(queue), current_index),
    )
    conn.commit()


def get_review_session_progress(conn):
    """Returns the saved Review Session progress as {"report_id",
    "queue": [{"symbol", "entry_date", "exit_date", "direction"}, ...],
    "current_index": N}, or None if there's no session in progress."""
    cur = conn.cursor()
    cur.execute("SELECT report_id, queue, current_index FROM trade_review_session_progress WHERE id = 1")
    row = cur.fetchone()
    if row is None:
        return None
    return {"report_id": row[0], "queue": row[1], "current_index": row[2]}


def clear_review_session_progress(conn):
    """Deletes the saved Review Session progress - called once a
    session finishes normally (every trade in it got reviewed or
    skipped)."""
    cur = conn.cursor()
    cur.execute("DELETE FROM trade_review_session_progress WHERE id = 1")
    conn.commit()


def get_tracked_symbols(conn):
    """
    Every symbol currently worth pre-warming a price cache for: every
    open position plus every watchlist ticker, deduplicated - symbols
    only (no entry dates/directions, which warming a plain price cache
    doesn't need).
    """
    positions = {p["symbol"] for p in get_open_positions(conn)}
    watchlist = {w["symbol"] for w in get_watchlist(conn)}
    return positions | watchlist


def get_cached_price_history(conn, symbol):
    """
    Returns {"history": {...parallel arrays...}, "fetched_for_date": date}
    for `symbol` from the persistent price cache (see
    charting.warm_price_cache_for_symbol()/fetch_history()), or None if
    nothing's cached for it yet.
    """
    cur = conn.cursor()
    cur.execute("SELECT history, fetched_for_date FROM price_cache WHERE symbol = %s", (symbol,))
    row = cur.fetchone()
    if row is None:
        return None
    return {"history": row[0], "fetched_for_date": row[1]}


def save_cached_price_history(conn, symbol, history_dict, fetched_for_date):
    """Saves (or overwrites) `symbol`'s cached daily price history -
    called by the after-close warming job and by the "add to watchlist"
    action, never by an interactive chart view itself."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO price_cache (symbol, history, fetched_for_date)
        VALUES (%s, %s, %s)
        ON CONFLICT (symbol) DO UPDATE SET
            history = EXCLUDED.history,
            fetched_for_date = EXCLUDED.fetched_for_date
        """,
        (symbol, Json(history_dict), fetched_for_date),
    )
    conn.commit()


def get_cached_next_earnings_date(conn, symbol):
    """
    Returns `symbol`'s cached next earnings date (a plain date), or None
    if either nothing's cached for it yet OR Yahoo Finance has no known
    upcoming date - both cases mean "don't show the earnings badge",
    which is why this doesn't distinguish the two.
    """
    cur = conn.cursor()
    cur.execute("SELECT next_earnings_date FROM earnings_cache WHERE symbol = %s", (symbol,))
    row = cur.fetchone()
    return row[0] if row else None


def save_cached_next_earnings_date(conn, symbol, next_earnings_date):
    """Saves (or overwrites) `symbol`'s cached next earnings date -
    `next_earnings_date` may be None (Yahoo Finance has no known
    upcoming date for this symbol). Called by the after-close warming
    job, never by an interactive chart view itself."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO earnings_cache (symbol, next_earnings_date, fetched_at)
        VALUES (%s, %s, NOW())
        ON CONFLICT (symbol) DO UPDATE SET
            next_earnings_date = EXCLUDED.next_earnings_date,
            fetched_at = NOW()
        """,
        (symbol, next_earnings_date),
    )
    conn.commit()


def clear_stale_price_cache(conn, expected_day):
    """
    Deletes any cached price history not tagged with `expected_day` -
    called by warm_price_cache.py once its own warming is done, which is
    the cleanup half of the price cache's lifecycle. Covers both an ordinary day's now-stale cache AND
    a symbol that's no longer tracked at all (removed from every
    watchlist, position closed) - either way, nothing refreshed it for
    `expected_day`, so it's safe to drop; a symbol that IS still tracked
    just gets a fresh row again at the next warming run.

    `expected_day` should be timeutil.expected_last_trading_day(), NOT
    timeutil.today_eastern() - passing the literal calendar day here
    used to delete a perfectly valid weekend cache (tagged with
    Friday's trading day) the moment this ran past Friday itself, since
    a plain calendar "today" never equals "Friday" again after the
    weekend starts.
    """
    cur = conn.cursor()
    cur.execute("DELETE FROM price_cache WHERE fetched_for_date != %s", (expected_day,))
    conn.commit()


def get_drawings(conn, symbol):
    """
    Returns every saved drawing (line/rect/arrow_up/arrow_down) for a
    symbol's chart - see charting.render_interactive_chart(). Keyed by
    symbol only, not by which page or trade you happened to be looking
    at when you drew it, since a support/resistance line drawn on a
    ticker's chart is just as relevant wherever else that ticker's
    chart shows up (Shortlist, Trade Analyzer, an archived snapshot).
    """
    cur = conn.cursor()
    cur.execute(
        "SELECT shape_type, x0, y0, x1, y1, color, width, opacity FROM chart_drawings WHERE symbol = %s",
        (symbol,),
    )
    return [
        {
            "type": row[0], "x0": row[1], "y0": row[2], "x1": row[3], "y1": row[4],
            "color": row[5], "width": row[6], "opacity": row[7],
        }
        for row in cur.fetchall()
    ]


def save_drawings(conn, symbol, drawings):
    """
    Replaces every saved drawing for a symbol with `drawings` - the
    chart component's current full list, sent back whenever something
    is added, moved, resized, or erased. Simplest to just wipe and
    rewrite the whole set rather than track individual edits, the same
    "recalculate from scratch" pattern already used for the trades
    table (see rebuild_trades()).
    """
    cur = conn.cursor()
    cur.execute("DELETE FROM chart_drawings WHERE symbol = %s", (symbol,))
    if drawings:
        cur.executemany(
            """
            INSERT INTO chart_drawings (symbol, shape_type, x0, y0, x1, y1, color, width, opacity)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (symbol, d["type"], d["x0"], d["y0"], d.get("x1"), d.get("y1"),
                 d["color"], d["width"], d["opacity"])
                for d in drawings
            ],
        )
    conn.commit()


def get_stop_loss(conn, symbol):
    """Returns the saved stop-loss price for a symbol, or None if one
    hasn't been set yet."""
    cur = conn.cursor()
    cur.execute("SELECT stop_loss FROM position_stops WHERE symbol = %s", (symbol,))
    row = cur.fetchone()
    return row[0] if row else None


def get_all_stop_losses(conn):
    """Returns every saved stop-loss as {symbol: stop_loss} - used by the
    Open Positions page to look them all up in one query instead of one
    per position."""
    cur = conn.cursor()
    cur.execute("SELECT symbol, stop_loss FROM position_stops")
    return {row[0]: row[1] for row in cur.fetchall()}


def set_stop_loss(conn, symbol, stop_loss):
    """Saves (or updates) the stop-loss price for a symbol - overwriting
    whatever was saved before, since a stop is something you move over
    the life of a trade (e.g. trailing it up as the position works).
    `updated_at` is computed in Python (US Eastern - see timeutil.py)
    rather than SQL's NOW(), which reflects the database server's own
    timezone (UTC on Neon), not yours.

    Also appends a stop_loss_events row every time this runs (manual
    edit or ma_strategy.py's auto-trailing alike, since both call this
    same function) - position_stops itself only ever holds the CURRENT
    value, so this is the only place that ever finds out a stop was set
    at all, let alone when. See that table's own note in init_db()."""
    cur = conn.cursor()
    now = timeutil.now_eastern()
    cur.execute(
        """
        INSERT INTO position_stops (symbol, stop_loss, updated_at)
        VALUES (%s, %s, %s)
        ON CONFLICT (symbol) DO UPDATE SET
            stop_loss = EXCLUDED.stop_loss,
            updated_at = EXCLUDED.updated_at
        """,
        (symbol, stop_loss, now),
    )
    cur.execute(
        "INSERT INTO stop_loss_events (symbol, stop_loss, set_at) VALUES (%s, %s, %s)",
        (symbol, stop_loss, now),
    )
    conn.commit()


def delete_stop_loss(conn, symbol):
    """
    Clears the saved stop-loss for a symbol - used when a stop of $0 is
    "saved" on the Shortlist page, which means "I don't have a stop for
    this anymore," not "my stop is literally zero dollars." (Storing an
    actual $0 stop would make the Open Positions page count nearly the
    whole position's value as heat.) Clearing a stop that was never set
    is a harmless no-op.

    Only clears the stop_loss column (UPDATE, not DELETE) - the row can
    also hold this symbol's MA Stop Rule settings now (see
    save_position_ma_settings()), which should survive clearing just
    the dollar stop.
    """
    cur = conn.cursor()
    cur.execute("UPDATE position_stops SET stop_loss = NULL WHERE symbol = %s", (symbol,))
    conn.commit()


# The built-in fallback for the MA Stop Rule's global settings (see
# ma_strategy.py) until you've saved your own on the Settings page -
# a 21-day MA, 2 closes on the wrong side of it to trigger, the MA
# needing to clear cost basis by 5% before a trailing stop takes over,
# and 1%/10% distance thresholds for the "approaching"/"extended"
# badges.
_DEFAULT_STRATEGY_SETTINGS = {
    "ma_period": 21, "closes_threshold": 2, "unlock_pct": 5.0,
    "approach_pct": 1.0, "extended_pct": 10.0,
}


def get_strategy_settings(conn):
    """
    Returns the saved global defaults for the MA Stop Rule (see
    ma_strategy.py) - one row, since this app has a single user.
    Falls back to _DEFAULT_STRATEGY_SETTINGS until you've saved your
    own on the Settings page.
    """
    cur = conn.cursor()
    cur.execute("SELECT ma_period, closes_threshold, unlock_pct, approach_pct, extended_pct FROM strategy_settings WHERE id = 1")
    row = cur.fetchone()
    if row is None:
        return dict(_DEFAULT_STRATEGY_SETTINGS)
    return {
        "ma_period": row[0], "closes_threshold": row[1], "unlock_pct": row[2],
        "approach_pct": row[3], "extended_pct": row[4],
    }


def save_strategy_settings(conn, ma_period, closes_threshold, unlock_pct, approach_pct, extended_pct):
    """Saves the global default MA Stop Rule settings - see get_strategy_settings()."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO strategy_settings (id, ma_period, closes_threshold, unlock_pct, approach_pct, extended_pct)
        VALUES (1, %s, %s, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            ma_period = EXCLUDED.ma_period,
            closes_threshold = EXCLUDED.closes_threshold,
            unlock_pct = EXCLUDED.unlock_pct,
            approach_pct = EXCLUDED.approach_pct,
            extended_pct = EXCLUDED.extended_pct
        """,
        (ma_period, closes_threshold, unlock_pct, approach_pct, extended_pct),
    )
    conn.commit()


def _merge_ma_settings(row, defaults):
    """Shared by get_position_ma_settings()/get_all_position_ma_settings()
    below - turns one position_stops row's MA columns (any of which may
    be NULL, meaning "use the global default") into a complete settings
    dict. `row` is (ma_stop_mode, ma_period, ma_closes_threshold,
    ma_unlock_pct, ma_approach_pct, ma_extended_pct)."""
    mode, ma_period, closes_threshold, unlock_pct, approach_pct, extended_pct = row
    return {
        "mode": mode or "off",
        "ma_period": ma_period if ma_period is not None else defaults["ma_period"],
        "closes_threshold": closes_threshold if closes_threshold is not None else defaults["closes_threshold"],
        "unlock_pct": unlock_pct if unlock_pct is not None else defaults["unlock_pct"],
        "approach_pct": approach_pct if approach_pct is not None else defaults["approach_pct"],
        "extended_pct": extended_pct if extended_pct is not None else defaults["extended_pct"],
    }


def get_position_ma_settings(conn, symbol, defaults):
    """
    Returns this position's MA Stop Rule settings, merged with the
    global `defaults` (see get_strategy_settings()) for any field this
    position hasn't customized - a position that's never been touched
    gets {"mode": "off", ...all the global defaults...}. `mode` is
    "off"/"manual"/"auto" (see pages/4_Open_Positions.py).

    Looks up one symbol - see get_all_position_ma_settings() below for
    the batched version the Open Positions page actually uses now, to
    avoid one round-trip per open position.
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT ma_stop_mode, ma_period, ma_closes_threshold, ma_unlock_pct, ma_approach_pct, ma_extended_pct
        FROM position_stops WHERE symbol = %s
        """,
        (symbol,),
    )
    row = cur.fetchone()
    if row is None:
        return {"mode": "off", **defaults}
    return _merge_ma_settings(row, defaults)


def get_all_position_ma_settings(conn, defaults):
    """
    Returns every position's MA Stop Rule settings as {symbol: settings},
    each already merged with the global `defaults` exactly like
    get_position_ma_settings() - one query instead of one per open
    position (the same batching get_all_stop_losses() already does for
    dollar stops). A symbol with no position_stops row at all (never
    touched) simply won't be a key here - look it up with
    `.get(symbol, {"mode": "off", **defaults})`.
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT symbol, ma_stop_mode, ma_period, ma_closes_threshold, ma_unlock_pct, ma_approach_pct, ma_extended_pct
        FROM position_stops
        """
    )
    return {row[0]: _merge_ma_settings(row[1:], defaults) for row in cur.fetchall()}


def save_position_ma_settings(conn, symbol, mode, ma_period, closes_threshold, unlock_pct, approach_pct, extended_pct):
    """
    Saves this position's MA Stop Rule mode and any per-position
    overrides - each of ma_period/closes_threshold/unlock_pct/
    approach_pct/extended_pct can be None to mean "use the global
    default instead" (see get_position_ma_settings()). Creates the
    position_stops row if it doesn't exist yet (e.g. no dollar
    stop-loss has ever been set for this symbol) - stop_loss is left
    untouched either way (not part of this INSERT/UPDATE at all), so
    this never affects whatever dollar stop is separately set via
    set_stop_loss().
    """
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO position_stops
            (symbol, ma_stop_mode, ma_period, ma_closes_threshold, ma_unlock_pct, ma_approach_pct, ma_extended_pct, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (symbol) DO UPDATE SET
            ma_stop_mode = EXCLUDED.ma_stop_mode,
            ma_period = EXCLUDED.ma_period,
            ma_closes_threshold = EXCLUDED.ma_closes_threshold,
            ma_unlock_pct = EXCLUDED.ma_unlock_pct,
            ma_approach_pct = EXCLUDED.ma_approach_pct,
            ma_extended_pct = EXCLUDED.ma_extended_pct,
            updated_at = EXCLUDED.updated_at
        """,
        (symbol, mode, ma_period, closes_threshold, unlock_pct, approach_pct, extended_pct, timeutil.now_eastern()),
    )
    conn.commit()


# Built-in fallback widths (relative proportions, not pixels - same
# units st.columns() takes) for the Open Positions table, until you've
# saved your own on the Settings page. "mode" is shared by all three
# O/M/A buttons - they're always the same width as each other, so
# there's no reason to adjust them individually.
_DEFAULT_OPEN_POSITIONS_COLUMN_WIDTHS = {
    "ticker": 0.7, "entry_date": 0.9, "shares": 0.6, "avg_price": 0.8,
    "current_price": 0.8, "unrealized_pl": 0.9, "stop_loss": 0.9,
    "mode": 0.3, "ma_signal": 3.5,
}


def get_open_positions_column_widths(conn):
    """
    Returns the saved relative column widths for the Open Positions
    table (see pages/4_Open_Positions.py) - a dict keyed by column
    name, merged with _DEFAULT_OPEN_POSITIONS_COLUMN_WIDTHS for
    anything not yet customized on the Settings page.
    """
    cur = conn.cursor()
    cur.execute("SELECT open_positions_column_widths FROM ui_settings WHERE id = 1")
    row = cur.fetchone()
    saved = row[0] if row else {}
    return {**_DEFAULT_OPEN_POSITIONS_COLUMN_WIDTHS, **saved}


def save_open_positions_column_widths(conn, widths):
    """Saves the Open Positions table's column widths - see get_open_positions_column_widths()."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO ui_settings (id, open_positions_column_widths)
        VALUES (1, %s)
        ON CONFLICT (id) DO UPDATE SET open_positions_column_widths = EXCLUDED.open_positions_column_widths
        """,
        (Json(widths),),
    )
    conn.commit()


def get_dashboard_visible_sections(conn, all_sections):
    """
    Returns the saved list of which Dashboard chart sections to show
    (see the Filters sidebar on dashboard.py), or `all_sections` itself
    (everything shown) if nothing's been customized yet - so this is a
    no-op for anyone who's never touched that control.
    """
    cur = conn.cursor()
    cur.execute("SELECT dashboard_visible_sections FROM ui_settings WHERE id = 1")
    row = cur.fetchone()
    if row is None or row[0] is None:
        return list(all_sections)
    return row[0]


def save_dashboard_visible_sections(conn, visible_sections):
    """Saves which Dashboard chart sections to show - see get_dashboard_visible_sections()."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO ui_settings (id, dashboard_visible_sections)
        VALUES (1, %s)
        ON CONFLICT (id) DO UPDATE SET dashboard_visible_sections = EXCLUDED.dashboard_visible_sections
        """,
        (Json(visible_sections),),
    )
    conn.commit()


def get_background_image(conn):
    """
    Returns the saved custom background image as {"bytes": ..., "mime":
    "image/png"}, or None if nothing's been uploaded (the default look
    applies). See nav.render_top_nav() for where this actually gets
    applied - every page calls that, so this shows up everywhere.
    """
    cur = conn.cursor()
    cur.execute("SELECT background_image, background_image_mime FROM ui_settings WHERE id = 1")
    row = cur.fetchone()
    if row is None or row[0] is None:
        return None
    return {"bytes": bytes(row[0]), "mime": row[1]}


def save_background_image(conn, image_bytes, mime_type):
    """Saves a custom background image - see get_background_image()."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO ui_settings (id, background_image, background_image_mime)
        VALUES (1, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            background_image = EXCLUDED.background_image,
            background_image_mime = EXCLUDED.background_image_mime
        """,
        (image_bytes, mime_type),
    )
    conn.commit()


def clear_background_image(conn):
    """Removes the custom background image, reverting to the default look."""
    cur = conn.cursor()
    cur.execute(
        "UPDATE ui_settings SET background_image = NULL, background_image_mime = NULL WHERE id = 1"
    )
    conn.commit()


def get_accent_color(conn):
    """Returns the saved chart accent color override (a "#rrggbb"
    string), or None if it's never been set/has been reset - see
    charting.py's _component_theme_colors() for where None falls back
    to the app's built-in default instead."""
    cur = conn.cursor()
    cur.execute("SELECT accent_color FROM ui_settings WHERE id = 1")
    row = cur.fetchone()
    return row[0] if row else None


def save_accent_color(conn, color):
    """Saves a custom chart accent color - see get_accent_color()."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO ui_settings (id, accent_color) VALUES (1, %s)
        ON CONFLICT (id) DO UPDATE SET accent_color = EXCLUDED.accent_color
        """,
        (color,),
    )
    conn.commit()


def clear_accent_color(conn):
    """Resets the chart accent color back to the app's built-in default."""
    cur = conn.cursor()
    cur.execute("UPDATE ui_settings SET accent_color = NULL WHERE id = 1")
    conn.commit()


def get_trade_colors(conn):
    """Returns the saved win/loss color override as {"good": ...,
    "critical": ...} - either key can be None (not saved/reset), meaning
    "use the app's built-in default" for that one - see charting.py's
    win_loss_color(). Returns {"good": None, "critical": None} if
    neither has ever been saved."""
    cur = conn.cursor()
    cur.execute("SELECT good_color, critical_color FROM ui_settings WHERE id = 1")
    row = cur.fetchone()
    if row is None:
        return {"good": None, "critical": None}
    return {"good": row[0], "critical": row[1]}


def save_trade_colors(conn, good_color, critical_color):
    """Saves custom win/loss colors - see get_trade_colors()."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO ui_settings (id, good_color, critical_color) VALUES (1, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            good_color = EXCLUDED.good_color,
            critical_color = EXCLUDED.critical_color
        """,
        (good_color, critical_color),
    )
    conn.commit()


def clear_trade_colors(conn):
    """Resets both win/loss colors back to the app's built-in defaults."""
    cur = conn.cursor()
    cur.execute("UPDATE ui_settings SET good_color = NULL, critical_color = NULL WHERE id = 1")
    conn.commit()


def get_nav_labels(conn):
    """Returns the saved nav-bar label overrides as {page_id: custom
    label} - a page_id missing from this dict means "use nav.py's own
    built-in default label for it," see nav.py's PAGES/render_top_nav()."""
    cur = conn.cursor()
    cur.execute("SELECT nav_labels FROM ui_settings WHERE id = 1")
    row = cur.fetchone()
    return row[0] if row and row[0] else {}


def save_nav_labels(conn, labels):
    """Saves the nav-bar label overrides - see get_nav_labels()."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO ui_settings (id, nav_labels) VALUES (1, %s)
        ON CONFLICT (id) DO UPDATE SET nav_labels = EXCLUDED.nav_labels
        """,
        (Json(labels),),
    )
    conn.commit()


def clear_nav_labels(conn):
    """Resets every nav-bar label back to its built-in default."""
    cur = conn.cursor()
    cur.execute("UPDATE ui_settings SET nav_labels = '{}' WHERE id = 1")
    conn.commit()


def get_account_value(conn, account=None):
    """Returns the saved Jan 1 (start-of-year) account value baseline,
    or None if it hasn't been set yet. This is a fixed starting point,
    not today's value - the Dashboard adds this year's deposits and
    profit/loss on top of it to arrive at today's calculated account
    value, so this number only needs to be set once a year instead of
    kept manually up to date.

    One baseline per account: `account` is one account number,
    UNASSIGNED (the old single balance lives here until you move it),
    or None for ALL accounts - the sum of every saved baseline."""
    cur = conn.cursor()
    if account is None:
        cur.execute("SELECT SUM(jan1_balance) FROM account_balances")
    else:
        cur.execute(
            "SELECT jan1_balance FROM account_balances WHERE account = %s",
            ("" if account == UNASSIGNED else account,),
        )
    row = cur.fetchone()
    return row[0] if row else None


def set_account_value(conn, account_value, account):
    """Saves (or updates) one account's Jan 1 balance baseline -
    overwriting whatever was saved before. Meant to be set once at the
    start of each year, not adjusted day to day (deposits and trading
    P/L already account for everything since then). `account` must be a
    specific account number or UNASSIGNED, never None. `updated_at` is
    computed in Python (US Eastern - see timeutil.py) rather than SQL's
    NOW(), which reflects the database server's own timezone (UTC on
    Neon), not yours."""
    assert account is not None, "set_account_value needs a specific account"
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO account_balances (account, jan1_balance, updated_at)
        VALUES (%s, %s, %s)
        ON CONFLICT (account) DO UPDATE SET
            jan1_balance = EXCLUDED.jan1_balance,
            updated_at = EXCLUDED.updated_at
        """,
        ("" if account == UNASSIGNED else account, account_value, timeutil.now_eastern()),
    )
    conn.commit()


def get_deposits(conn, account=None):
    """Returns every deposit/withdrawal ever recorded (for `account` -
    None means all accounts), oldest first, as
    {"id", "deposit_date", "amount"} dictionaries. A withdrawal is
    stored as a negative amount - summing this column is all the
    calculated account value needs, so there's no separate table or
    sign-flipping logic for the two."""
    clause, params = _account_clause(account)
    cur = conn.cursor()
    cur.execute(f"SELECT id, deposit_date, amount FROM deposits WHERE TRUE{clause} ORDER BY deposit_date", params)
    return [{"id": row[0], "deposit_date": row[1], "amount": row[2]} for row in cur.fetchall()]


def add_deposit(conn, deposit_date, amount, account):
    """Records one deposit (positive amount) or withdrawal (negative
    amount) into one account (a number, or UNASSIGNED)."""
    assert account is not None, "add_deposit needs a specific account"
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO deposits (deposit_date, amount, account) VALUES (%s, %s, %s)",
        (deposit_date, amount, None if account == UNASSIGNED else account),
    )
    conn.commit()


def delete_deposit(conn, deposit_id):
    """Removes one deposit/withdrawal (e.g. one entered by mistake)."""
    cur = conn.cursor()
    cur.execute("DELETE FROM deposits WHERE id = %s", (deposit_id,))
    conn.commit()


def get_realized_pl_since(conn, since_date, account=None):
    """Total profit/loss of every closed trade exited on or after
    since_date (in `account` - None means all) - used to build up this
    year's calculated account value on top of the Jan 1 baseline,
    without double-counting trades from before then (those are already
    baked into that baseline)."""
    clause, params = _account_clause(account)
    cur = conn.cursor()
    cur.execute(
        f"SELECT COALESCE(SUM(profit_loss), 0) FROM trades WHERE exit_date >= %s{clause}",
        (since_date, *params),
    )
    return cur.fetchone()[0]


_DEFAULT_POSITION_SIZING_SETTINGS = {
    "ideal_baseline_pct": 2.0, "window_size": 5, "loss_threshold": 3,
    "win_threshold": 4, "tier_pcts": [100, 75, 50, 25],
}


def get_position_sizing_settings(conn):
    """
    Returns the saved Position Management settings (see
    position_sizing.py) - one row, since this app has a single user.
    Falls back to _DEFAULT_POSITION_SIZING_SETTINGS until you've saved
    your own on the Settings page.
    """
    cur = conn.cursor()
    cur.execute(
        "SELECT ideal_baseline_pct, window_size, loss_threshold, win_threshold, tier_pcts "
        "FROM position_sizing_settings WHERE id = 1"
    )
    row = cur.fetchone()
    if row is None:
        return dict(_DEFAULT_POSITION_SIZING_SETTINGS)
    return {
        "ideal_baseline_pct": row[0], "window_size": row[1], "loss_threshold": row[2],
        "win_threshold": row[3], "tier_pcts": row[4],
    }


def save_position_sizing_settings(conn, ideal_baseline_pct, window_size, loss_threshold, win_threshold, tier_pcts):
    """Saves the Position Management settings - see get_position_sizing_settings()."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO position_sizing_settings
            (id, ideal_baseline_pct, window_size, loss_threshold, win_threshold, tier_pcts)
        VALUES (1, %s, %s, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            ideal_baseline_pct = EXCLUDED.ideal_baseline_pct,
            window_size = EXCLUDED.window_size,
            loss_threshold = EXCLUDED.loss_threshold,
            win_threshold = EXCLUDED.win_threshold,
            tier_pcts = EXCLUDED.tier_pcts
        """,
        (ideal_baseline_pct, window_size, loss_threshold, win_threshold, Json(tier_pcts)),
    )
    conn.commit()


_DEFAULT_POSITION_SIZING_STATE = {
    "current_tier_index": 0, "last_down_window_key": None, "last_up_window_key": None,
}


def get_position_sizing_state(conn):
    """Returns the saved Position Management tier state (see
    position_sizing.evaluate_position_sizing()), or the "full size, no
    history" default if it's never been evaluated yet."""
    cur = conn.cursor()
    cur.execute(
        "SELECT current_tier_index, last_down_window_key, last_up_window_key "
        "FROM position_sizing_state WHERE id = 1"
    )
    row = cur.fetchone()
    if row is None:
        return dict(_DEFAULT_POSITION_SIZING_STATE)
    return {"current_tier_index": row[0], "last_down_window_key": row[1], "last_up_window_key": row[2]}


def _save_position_sizing_state(conn, current_tier_index, last_down_window_key, last_up_window_key):
    """Saves the Position Management tier state - internal, called only
    by position_sizing.evaluate_position_sizing() after it decides
    whether a step happened."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO position_sizing_state (id, current_tier_index, last_down_window_key, last_up_window_key, updated_at)
        VALUES (1, %s, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            current_tier_index = EXCLUDED.current_tier_index,
            last_down_window_key = EXCLUDED.last_down_window_key,
            last_up_window_key = EXCLUDED.last_up_window_key,
            updated_at = EXCLUDED.updated_at
        """,
        (current_tier_index, last_down_window_key, last_up_window_key, timeutil.now_eastern()),
    )
    conn.commit()


def get_monthly_reminder_sent(conn, month_start):
    """When the review reminder email for the month starting
    `month_start` was sent, or None if it hasn't been."""
    cur = conn.cursor()
    cur.execute("SELECT sent_at FROM monthly_review_reminders WHERE month_start = %s", (month_start,))
    row = cur.fetchone()
    return row[0] if row else None


def mark_monthly_reminder_sent(conn, month_start):
    """Records that the review reminder for the month starting
    `month_start` went out (Eastern time, same as every other stamp here)."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO monthly_review_reminders (month_start, sent_at) VALUES (%s, %s)
        ON CONFLICT (month_start) DO UPDATE SET sent_at = EXCLUDED.sent_at
        """,
        (month_start, timeutil.now_eastern()),
    )
    conn.commit()


def get_daily_report_status(conn, report_date):
    """Returns when the daily PDF report was generated/emailed for a
    given date, or None if it hasn't been yet - used by the
    Journal Session's "Email Daily Report" button to show whether
    today's report was already sent."""
    cur = conn.cursor()
    cur.execute("SELECT generated_at FROM daily_reports WHERE report_date = %s", (report_date,))
    row = cur.fetchone()
    return row[0] if row else None


def mark_daily_report_generated(conn, report_date):
    """Records that the daily report for a date has been generated and
    emailed - overwriting any earlier timestamp, since re-generating on
    purpose (the button can be clicked more than once a day) should
    always count as the latest "done" marker. `generated_at` is
    computed in Python (US Eastern - see timeutil.py) rather than
    SQL's NOW(), which reflects the database server's own timezone
    (UTC on Neon) - this value is shown directly on the Journal Session
    screen ("emailed at H:MM AM/PM"), so it needs to be your
    time, not the server's."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO daily_reports (report_date, generated_at)
        VALUES (%s, %s)
        ON CONFLICT (report_date) DO UPDATE SET generated_at = EXCLUDED.generated_at
        """,
        (report_date, timeutil.now_eastern()),
    )
    conn.commit()
