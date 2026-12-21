"""Alpaca paper-trading client: market data, account/positions, order submission.

Credentials come from the env vars named in agent_config.yaml -> credentials
(APCA_API_KEY_ID / APCA_API_SECRET_KEY for the main account; a profile's
config/profiles/<name>/agent_config.yaml names its own) via config.require_env
— never from a file. Trading is hard-locked to Alpaca's paper endpoint: see
trading_client() and risk_limits.yaml -> operational.allow_live_trading (plan §9,
API-key-scope guardrail).

submit_market_order() has no knowledge of approvals — it is the low-level Alpaca
call. Callers MUST go through execute/order_manager.py, which enforces the kill
switch and the approval-record match before ever reaching this module.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.enums import Adjustment
from alpaca.data.requests import StockBarsRequest, StockLatestQuoteRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest, StopOrderRequest

from trading_agent.config import PROFILE, alpaca_credential_env_vars, load_risk_limits, require_env
from trading_agent.guardrails import is_option_symbol


def _credentials(profile: str = PROFILE) -> tuple[str, str]:
    key_var, secret_var = alpaca_credential_env_vars(profile)
    return require_env(key_var), require_env(secret_var)


def trading_client(profile: str = PROFILE) -> TradingClient:
    risk = load_risk_limits(profile).get("operational", {})
    if risk.get("allow_live_trading"):
        raise RuntimeError(
            "allow_live_trading is set in config/risk_limits.yaml — refusing to "
            "construct a trading client automatically. That flag exists to force "
            "a deliberate, reviewed code change (not a config flip) before this "
            "project ever talks to a live trading endpoint."
        )
    key_id, secret_key = _credentials(profile)
    return TradingClient(api_key=key_id, secret_key=secret_key, paper=True)


def data_client() -> StockHistoricalDataClient:
    key_id, secret_key = _credentials()
    return StockHistoricalDataClient(api_key=key_id, secret_key=secret_key)


def _client_for(profile: str) -> TradingClient:
    """This process's own account by default; another profile's when asked (the
    daily summary compares the accounts side by side, read-only)."""
    return trading_client() if profile == PROFILE else trading_client(profile)


def get_account(profile: str = PROFILE) -> dict[str, Any]:
    return _client_for(profile).get_account().model_dump(mode="json")


def get_positions() -> list[dict[str, Any]]:
    return [p.model_dump(mode="json") for p in trading_client().get_all_positions()]


def get_filled_orders(since: datetime | None = None) -> list[dict[str, Any]]:
    """Every order that filled (even partly) since `since` — default: all of
    the account's history — oldest first, with Alpaca's own fill price/qty and
    fill time. data/trades/ records an order the instant it's submitted, as
    `pending_new` with no fill price, and nothing polls it afterwards, so those
    files can't say what a SELL actually netted; this can. Read-only."""
    from alpaca.common.enums import Sort
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    client = trading_client()
    after = since or datetime(2020, 1, 1, tzinfo=timezone.utc)
    seen: set[str] = set()
    filled: list[dict[str, Any]] = []
    while True:
        page = client.get_orders(
            GetOrdersRequest(status=QueryOrderStatus.CLOSED, limit=500, direction=Sort.ASC, after=after)
        )
        fresh = [o for o in page if str(o.id) not in seen]
        for order in fresh:
            seen.add(str(order.id))
            if order.filled_qty and float(order.filled_qty) > 0 and order.filled_at:
                filled.append(order.model_dump(mode="json"))
        if len(page) < 500 or not fresh:
            break
        after = page[-1].submitted_at
    return sorted(filled, key=lambda o: (o["filled_at"], o["id"]))


def get_equity_by_close(profile: str = PROFILE) -> dict[str, float]:
    """Account equity at the close of each past trading day, keyed by that
    session's ET date (YYYY-MM-DD). Alpaca stamps each daily point 00:00 UTC,
    which is 8pm ET the evening BEFORE the stamped date — so the point stamped
    2026-10-07 is Tuesday 10-06's close, and converting to ET dates it
    correctly (it equals the account's `last_equity` on 10-07). Days before the
    account existed (equity 0) are dropped. Today's session appears here only
    after it closes and the day rolls over; callers use get_account() for
    "now". Read-only."""
    from zoneinfo import ZoneInfo

    from alpaca.trading.requests import GetPortfolioHistoryRequest

    history = _client_for(profile).get_portfolio_history(GetPortfolioHistoryRequest(period="1A", timeframe="1D"))
    et = ZoneInfo("America/New_York")
    return {
        datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(et).strftime("%Y-%m-%d"): float(equity)
        for ts, equity in zip(history.timestamp, history.equity)
        if equity and equity > 0
    }


DIVIDEND_PAGE_SIZE = 100


def get_dividend_cash(profile: str = PROFILE, since: str | None = None) -> dict[str, float]:
    """Cash dividends credited to an account, net of any withholding, summed by the
    ET date Alpaca credited them (the pay date), from `since` (YYYY-MM-DD) on.
    Every DIV* activity counts (DIV, and the DIVNRA/DIVTW withholding that offsets
    it). Read-only.

    Alpaca leaves a dividend out of equity between its ex-date and its pay date,
    then adds it as cash on the pay date: on 2026-12-18 SPY went ex-dividend and the
    account's equity dropped with the price, and on 2026-12-16 a COST dividend on
    shares sold weeks earlier arrived as $90 of cash. reporting/validation.py uses
    this to measure the account on price returns, like its benchmark."""
    params: dict[str, Any] = {"activity_types": "DIV,DIVCGL,DIVCGS,DIVFEE,DIVFT,DIVNRA,DIVROC,DIVTW,DIVTXEX",
                              "direction": "asc", "page_size": DIVIDEND_PAGE_SIZE}
    if since:
        params["after"] = since
    out: dict[str, float] = {}
    while True:
        page = _client_for(profile).get("/account/activities", params) or []
        for activity in page:
            day = str(activity.get("date") or "")[:10]
            if day and (since is None or day >= since):
                out[day] = out.get(day, 0.0) + float(activity.get("net_amount") or 0.0)
        if len(page) < DIVIDEND_PAGE_SIZE:
            return out
        params["page_token"] = page[-1]["id"]


def get_latest_quote(ticker: str) -> dict[str, Any]:
    request = StockLatestQuoteRequest(symbol_or_symbols=ticker)
    quotes = data_client().get_stock_latest_quote(request)
    return quotes[ticker].model_dump(mode="json")


def get_mid_price(ticker: str) -> float | None:
    """Midpoint of the latest bid/ask, or whichever side exists, or None.
    The midpoint is used where the question is "where is the price", not
    "what would a fill cost": on thinly traded names the ask alone can sit
    10-50% above the bid."""
    quote = get_latest_quote(ticker)
    sides = [float(quote.get(k) or 0.0) for k in ("bid_price", "ask_price")]
    sides = [s for s in sides if s > 0]
    return sum(sides) / len(sides) if sides else None


# Alpaca's free market-data plan gives real-time quotes from IEX only, one
# exchange whose top of book is often far wider than the market: at the 2026-10-22
# close IEX showed AMD $486.59/$529.39 (8.4%) while the consolidated (SIP) quote,
# 15 minutes delayed, was $505.64/$505.80 (0.03%). The spread check refused AMD and
# TXN on that, the only real BUY signals that week. Real-time SIP is refused on this
# plan ("subscription does not permit querying recent SIP data"); delayed SIP and
# the IEX last trade (a real execution) are not.
MAX_TRADE_AGE_MINUTES = 15


def get_latest_trade(ticker: str) -> dict[str, Any]:
    from alpaca.data.requests import StockLatestTradeRequest

    trades = data_client().get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=ticker))
    return trades[ticker].model_dump(mode="json")


def get_delayed_quote(ticker: str) -> dict[str, Any]:
    """The consolidated (SIP) quote, 15 minutes delayed: the real market's
    spread, used to judge whether a name is liquid enough to buy."""
    from alpaca.data.enums import DataFeed

    quotes = data_client().get_stock_latest_quote(
        StockLatestQuoteRequest(symbol_or_symbols=ticker, feed=DataFeed.DELAYED_SIP)
    )
    return quotes[ticker].model_dump(mode="json")


def get_live_price(ticker: str, max_age_minutes: float = MAX_TRADE_AGE_MINUTES) -> tuple[float | None, str | None]:
    """(price, source): the latest IEX trade when it is under `max_age_minutes`
    old ("live_trade"), else the IEX bid/ask midpoint ("live_mid"), else
    (None, None). A trade is a price someone actually paid; the IEX quote is
    only one exchange's book."""
    try:
        trade = get_latest_trade(ticker)
        price = float(trade.get("price") or 0.0)
        stamp = datetime.fromisoformat(str(trade.get("timestamp")).replace("Z", "+00:00"))
        if price > 0 and datetime.now(timezone.utc) - stamp <= timedelta(minutes=max_age_minutes):
            return price, "live_trade"
    except Exception:  # noqa: BLE001 - fall back to the quote
        pass
    mid = get_mid_price(ticker)
    return (mid, "live_mid") if mid else (None, None)


# Split- and dividend-adjusted by default. Raw bars turned the 4-for-1 splits of
# QUAL and MTUM on 2026-11-05 into a -76% "crash" that the technical score, the
# 52-week trend, the timing check and the entry-quality range all read as real.
# The latest bar is never rescaled, so the last close is still today's price.
BAR_ADJUSTMENT = Adjustment.ALL


def get_recent_bars(
    ticker: str, lookback_days: int = 120, adjustment: Adjustment = BAR_ADJUSTMENT
) -> list[dict[str, Any]]:
    # 120 calendar days ~= 85 trading days after weekends/holidays — comfortably
    # above scoring.recommendation_engine.MIN_BARS_FOR_TECHNICAL (50). A lower
    # default (60 calendar days ~= 40 trading days) was silently starving every
    # call of technical_score(), which falls back to a flat neutral score below
    # that threshold — see MIN_BARS_FOR_TECHNICAL's docstring.
    request = StockBarsRequest(
        symbol_or_symbols=ticker,
        timeframe=TimeFrame.Day,
        start=datetime.now(timezone.utc) - timedelta(days=lookback_days),
        adjustment=adjustment,
    )
    bars = data_client().get_stock_bars(request)
    symbol_bars = bars[ticker] if ticker in bars.data else []
    return [bar.model_dump(mode="json") for bar in symbol_bars]


def get_recent_bars_multi(symbols: list[str], lookback_days: int = 120) -> dict[str, list[dict[str, Any]]]:
    """Daily bars for many symbols in one request: {symbol: [bar, ...]}. Used by
    the liquid-candidate screen, which looks at ~50 symbols per checkpoint."""
    if not symbols:
        return {}
    request = StockBarsRequest(
        symbol_or_symbols=sorted(set(symbols)),
        timeframe=TimeFrame.Day,
        start=datetime.now(timezone.utc) - timedelta(days=lookback_days),
        adjustment=BAR_ADJUSTMENT,
    )
    bars = data_client().get_stock_bars(request)
    return {sym: [bar.model_dump(mode="json") for bar in bars[sym]] for sym in bars.data}


def _bar_et_date(bar: dict[str, Any]) -> str:
    """The ET session date a daily bar belongs to (bars are stamped at midnight ET)."""
    from zoneinfo import ZoneInfo

    stamp = str(bar["timestamp"]).replace("Z", "+00:00")
    return datetime.fromisoformat(stamp).astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def get_closing_price(symbol: str, day: str) -> float | None:
    """The close of `symbol`'s daily bar for the ET session `day`, or None if
    there is no such bar (not a trading day, or not published yet). Never a
    guess — callers fall back to a quote or report unavailable."""
    from zoneinfo import ZoneInfo

    today_et = datetime.now(ZoneInfo("America/New_York")).date()
    lookback = max((today_et - datetime.strptime(day, "%Y-%m-%d").date()).days, 0) + 7
    try:
        # Raw, not adjusted: callers compare it with a price recorded on the day
        # (a recommendation's reference price, an order's fill).
        bars = get_recent_bars(symbol, lookback_days=lookback, adjustment=Adjustment.RAW)
    except Exception:  # noqa: BLE001 - a missing bar must degrade to None, never raise
        return None
    try:
        for bar in bars:
            if _bar_et_date(bar) == day:
                close = float(bar["close"])
                return close if close > 0 else None
    except (KeyError, ValueError, TypeError):
        return None
    return None


def get_market_return_pct(symbol: str, lookback_days: int = 5, day: str | None = None) -> float | None:
    """Daily % change for `symbol`.

    With `day` (an ET session date) it is that session's close against the
    session before it, and None if either bar is missing — it never quietly
    reports a different day's move. The daily summary uses this: run at
    3:55pm, "the latest bar" can be the PREVIOUS session's, which then got set
    against today's portfolio return.

    Without `day`: the most recent daily bar against the one before it. If
    called after today's session closes, that's today's move; if called
    intraday, it's the last fully-formed bar (typically yesterday's), same lag
    technical_score() already has for any ticker. None when bars aren't
    available, never a guess — used by orchestrator.run_checkpoint()'s
    market-regime stop-loss dampening (once per checkpoint, for SPY).
    """
    try:
        bars = get_recent_bars(symbol, lookback_days=lookback_days)
    except Exception:  # noqa: BLE001 - a benchmark read must degrade to None, never raise
        return None
    if day is not None:
        try:
            dates = [_bar_et_date(b) for b in bars]
        except (KeyError, ValueError, TypeError):
            return None
        if day not in dates or dates.index(day) == 0:
            return None
        index = dates.index(day)
        prior_close, close = float(bars[index - 1]["close"]), float(bars[index]["close"])
    else:
        if len(bars) < 2:
            return None
        prior_close, close = float(bars[-2]["close"]), float(bars[-1]["close"])
    if prior_close <= 0:
        return None
    return round((close - prior_close) / prior_close * 100, 2)


def get_news_headlines(ticker: str, limit: int = 5) -> list[dict[str, str]]:
    """Recent headlines for `ticker` from Alpaca's news API (Benzinga feed), on
    the Alpaca keys this project already uses, so no new credential (plan §7.1).
    The research fallback after Yahoo's RSS feed. [] on any failure, never raises."""
    try:
        from alpaca.data.historical.news import NewsClient
        from alpaca.data.requests import NewsRequest

        key_id, secret_key = _credentials()
        news = NewsClient(api_key=key_id, secret_key=secret_key).get_news(
            NewsRequest(symbols=ticker.upper(), limit=limit)
        )
        items = news.data.get("news", []) if hasattr(news, "data") else []
        out = []
        for item in items[:limit]:
            item = item.model_dump(mode="json") if hasattr(item, "model_dump") else dict(item)
            if item.get("headline"):
                out.append({"title": item["headline"], "url": item.get("url") or "",
                            "published": str(item.get("created_at") or "")})
        return out
    except Exception:
        return []


def get_market_movers(top_n: int = 20) -> dict[str, Any]:
    """Top gainers/losers by % move, if your Alpaca plan exposes the screener
    endpoint. Never raises — falls back to an empty result so a checkpoint run
    can still proceed off the configured watchlist alone (plan §12: no secondary
    screening vendor is wired up yet).
    """
    try:
        from alpaca.data.historical.screener import ScreenerClient
        from alpaca.data.requests import MarketMoversRequest

        key_id, secret_key = _credentials()
        client = ScreenerClient(api_key=key_id, secret_key=secret_key)
        movers = client.get_market_movers(MarketMoversRequest(top=top_n))
        return {
            "gainers": [m.model_dump(mode="json") for m in movers.gainers],
            "losers": [m.model_dump(mode="json") for m in movers.losers],
        }
    except Exception as exc:  # screener may be unavailable on some plans/SDK versions
        return {"gainers": [], "losers": [], "error": str(exc)}


def submit_market_order(ticker: str, side: str, qty: float) -> dict[str, Any]:
    """Submit a paper market order. No approval check here — see module docstring.

    The options ban is the one rule enforced at this depth as well as in
    order_manager: "never" has to hold even for a caller that bypasses the gate.
    """
    if is_option_symbol(ticker):
        raise ValueError(
            f"Refusing to submit an order for options contract {ticker} — "
            "this project never trades options."
        )

    order_side = OrderSide.BUY if side.upper() == "BUY" else OrderSide.SELL
    request = MarketOrderRequest(
        symbol=ticker,
        qty=qty,
        side=order_side,
        time_in_force=TimeInForce.DAY,
    )
    return trading_client().submit_order(request).model_dump(mode="json")


def submit_limit_order(ticker: str, side: str, qty: float, limit_price: float) -> dict[str, Any]:
    """Submit a paper DAY limit order. No approval check here — see module docstring.

    Same options ban as submit_market_order(). A limit bounds the fill price,
    which a market order queued before the open does not: FVNNU 2026-10-09
    was submitted pre-market against a ~$16 quote and filled at the open at
    $149.96.
    """
    if is_option_symbol(ticker):
        raise ValueError(
            f"Refusing to submit an order for options contract {ticker} — "
            "this project never trades options."
        )
    if not limit_price or limit_price <= 0:
        raise ValueError(f"Refusing a limit order for {ticker} with limit price {limit_price}.")

    order_side = OrderSide.BUY if side.upper() == "BUY" else OrderSide.SELL
    request = LimitOrderRequest(
        symbol=ticker,
        qty=qty,
        side=order_side,
        limit_price=limit_price,
        time_in_force=TimeInForce.DAY,
    )
    return trading_client().submit_order(request).model_dump(mode="json")


def get_trading_session(day: str) -> tuple[datetime, datetime] | None:
    """(open, close) of the regular session on ET date `day` as aware datetimes,
    or None when the market is closed that day (weekend or holiday). Raises when
    the calendar can't be read: callers decide what an unknown calendar means."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from alpaca.trading.requests import GetCalendarRequest

    when = date.fromisoformat(day)
    sessions = trading_client().get_calendar(GetCalendarRequest(start=when, end=when))
    et = ZoneInfo("America/New_York")
    for session in sessions:
        if str(session.date) == day:
            def _aware(value: datetime) -> datetime:
                return value.replace(tzinfo=et) if value.tzinfo is None else value
            return _aware(session.open), _aware(session.close)
    return None


def get_open_orders(symbol: str | None = None) -> list[dict[str, Any]]:
    """Every open (not yet filled, cancelled or expired) order, optionally for one symbol."""
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    request = GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500,
                               symbols=[symbol.upper()] if symbol else None)
    return [o.model_dump(mode="json") for o in trading_client().get_orders(request)]


def get_order(order_id: str) -> dict[str, Any]:
    return trading_client().get_order_by_id(order_id).model_dump(mode="json")


def cancel_order(order_id: str) -> None:
    trading_client().cancel_order_by_id(order_id)


def submit_stop_order(ticker: str, qty: float, stop_price: float) -> dict[str, Any]:
    """A GTC stop SELL that rests at Alpaca: it fires at the broker when the price
    trades through `stop_price`, without waiting for the next checkpoint. SELL
    only, and only execute/protective_stops.py calls it, sized to what is held
    (it can never open a short). Same options ban as the other submit_* calls."""
    if is_option_symbol(ticker):
        raise ValueError(
            f"Refusing to submit an order for options contract {ticker} — "
            "this project never trades options."
        )
    if not stop_price or stop_price <= 0 or not qty or qty <= 0:
        raise ValueError(f"Refusing a stop order for {ticker}: qty {qty}, stop {stop_price}.")
    request = StopOrderRequest(
        symbol=ticker,
        qty=qty,
        side=OrderSide.SELL,
        stop_price=round(stop_price, 2),
        time_in_force=TimeInForce.GTC,
    )
    return trading_client().submit_order(request).model_dump(mode="json")


def get_positions_for(profile: str) -> list[dict[str, Any]]:
    """Another account's positions (the validation scorecard reads both)."""
    return [p.model_dump(mode="json") for p in _client_for(profile).get_all_positions()]


def get_open_orders_for(profile: str) -> list[dict[str, Any]]:
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    request = GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)
    return [o.model_dump(mode="json") for o in _client_for(profile).get_orders(request)]


def get_orders_since(profile: str, since: datetime) -> list[dict[str, Any]]:
    """Every order an account placed since `since`, any status (filled, expired,
    cancelled, open), oldest first. Read-only."""
    from alpaca.common.enums import Sort
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    client = _client_for(profile)
    after, seen, out = since, set(), []
    while True:
        page = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, limit=500,
                                                  direction=Sort.ASC, after=after))
        fresh = [o for o in page if str(o.id) not in seen]
        for order in fresh:
            seen.add(str(order.id))
            out.append(order.model_dump(mode="json"))
        if len(page) < 500 or not fresh:
            break
        after = page[-1].submitted_at
    return out


def get_trading_sessions(start: str, end: str) -> dict[str, tuple[datetime, datetime]]:
    """{ET date: (open, close)} for every session from `start` to `end` inclusive."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from alpaca.trading.requests import GetCalendarRequest

    et = ZoneInfo("America/New_York")
    sessions = trading_client().get_calendar(
        GetCalendarRequest(start=date.fromisoformat(start), end=date.fromisoformat(end)))

    def aware(value: datetime) -> datetime:
        return value.replace(tzinfo=et) if value.tzinfo is None else value

    return {str(s.date): (aware(s.open), aware(s.close)) for s in sessions}
