"""The TradeLocker gateway: the only module in the project that talks to the broker.

Everything the execution engine needs from the broker goes through here, and
this module enforces three things the engine cannot be trusted to enforce
itself:

1. **Demo only.** :func:`assert_demo_environment` refuses anything that is not
   the demo environment, and it checks *both* the configured environment name
   and the resolved host. A configuration that says ``demo`` while pointing at
   ``live.tradelocker.com`` is refused rather than trusted.
2. **Nothing is guessed.** The instrument id, the trade route id, the account
   number, the contract size, the lot step and the minimum lot are all read
   from the broker and then checked against the values a human confirmed. A
   mismatch produces a spec with ``verified=False`` and a reason, never a
   fallback number.
3. **Credentials never appear in an error.** The broker's exceptions embed the
   request URL, and the request headers carry the account token. Every error
   that crosses this module's boundary is scrubbed.

The write surface is deliberately small: a market entry, a stop/target change
on an open position, and a quantity reduction. There is no "close everything",
no "cancel everything", and no way to reach a live account.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlparse

from rade.execution.broker import (
    BrokerError,
    BrokerOrder,
    BrokerPosition,
    BrokerQuote,
    BrokerRefused,
    BrokerSpec,
    OrderAck,
)

__all__ = [
    "DEMO_HOST",
    "TradeLockerGateway",
    "assert_demo_environment",
    "assert_destination",
    "tradelocker_gateway_from_env",
]

#: The only host this project will ever talk to.
DEMO_HOST = "demo.tradelocker.com"

#: Tokens that must never survive into an exception message.
_SECRET_RE = re.compile(
    r"(?i)\b(authorization|access_token|refresh_token|password|api[-_]?key)\b"
    r"\s*[:=]\s*\S+"
)

#: How the broker's edge refuses us when it is throttling or down, as opposed
#: to answering. These are the responses that mean "nothing was decided": an
#: HTML page where JSON belongs, or a gateway status code. The same call a
#: second later usually succeeds, so it is worth repeating - and on 2026-11-17
#: at 13:11 a single "Access denied" page cost a trade that the bot had already
#: validated and sized.
TRANSIENT_MARKERS = (
    "<!doctype html",
    "<html",
    "access denied",
    "too many requests",
    "request failed",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "connection reset",
    "connection aborted",
    "timed out",
    "timeout",
    "429",
    "502",
    "503",
    "504",
)

#: Attempts for a *read*. The SDK already repeats every request up to four
#: times a second apart when the transport complains, so a large number here
#: stacks on top of that: one logical read becoming sixteen HTTP calls is how
#: a throttled edge is turned into a banned one.
READ_ATTEMPTS = 2
READ_BACKOFF_S = 0.8

#: How many consecutive edge refusals open the breaker, and how long it stays
#: open. This is what stops a burst of signal copies - three arrived at
#: 13:11 today - from hammering a firewall that is refusing us anyway. Each
#: further refusal while it is open extends the cooldown, so a persistent
#: block backs off further without ever becoming permanent.
EDGE_BREAKER_AFTER = 2
EDGE_COOLDOWN_S = 60.0
EDGE_COOLDOWN_CAP = 5


def is_transient(exc: BaseException | str) -> bool:
    """True when the failure is the broker's edge, not the broker's answer."""
    text = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    lowered = text.lower()
    return any(marker in lowered for marker in TRANSIENT_MARKERS)



def _scrub(text: str, *secrets: str | None) -> str:
    """Remove anything that could be a credential from an error message."""
    out = str(text)
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return _SECRET_RE.sub(r"\1=***", out)


def assert_demo_environment(environment: str, base_url: str) -> None:
    """Refuse to run anywhere but the TradeLocker demo environment.

    Both the environment name and the resolved host are checked. The name
    alone is not enough: the base URL is a separate setting, and a
    configuration that says ``demo`` while pointing at the live host is a
    configuration that must fail rather than be believed.
    """
    env = (environment or "").strip().lower()
    if env != "demo":
        raise BrokerRefused(
            f"refusing a non-demo TradeLocker environment ({env or 'unset'}); "
            "this project has no live-account execution path"
        )
    host = (urlparse(base_url or "").hostname or "").lower()
    if host != DEMO_HOST:
        raise BrokerRefused(
            f"refusing a TradeLocker base URL that is not the demo host "
            f"(host={host or 'unset'!r})"
        )


def assert_destination(environment: str, base_url: str, server: str,
                       account_id: int, *,
                       expected_server: str | None = None,
                       expected_account_id: int | None = None) -> None:
    """Refuse anything that is not the approved destination account.

    The environment/host guard is applied first and is never skipped. On top of
    it, when an expected server or account is configured, both must match. A
    destination that is not the one a human approved fails loudly rather than
    spending money somewhere else.
    """
    assert_demo_environment(environment, base_url)
    if expected_server:
        got = (server or "").strip()
        if got != expected_server.strip():
            raise BrokerRefused(
                f"refusing a TradeLocker server {got!r}; the approved destination "
                f"is {expected_server!r}"
            )
    if expected_account_id:
        try:
            got_id = int(account_id or 0)
        except (TypeError, ValueError):
            got_id = 0
        if got_id != int(expected_account_id):
            raise BrokerRefused(
                f"refusing TradeLocker account {got_id}; the approved destination "
                f"is {int(expected_account_id)}"
            )


def _epoch_ms_to_dt(value: Any) -> datetime | None:
    try:
        ms = float(value)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)


class TradeLockerGateway:
    """A :class:`rade.execution.broker.Broker` backed by the demo account.

    The client is injected rather than constructed here, so a test can supply
    a double without this module importing the SDK at import time.
    """

    def __init__(self, client: Any, *, environment: str, base_url: str,
                 symbol: str = "XAUUSD",
                 confirmed_contract_units: float | None = None,
                 account_id: int | None = None,
                 server: str = "",
                 expected_server: str | None = None,
                 expected_account_id: int | None = None,
                 secrets: tuple[str, ...] = (),
                 log: Callable[[str], None] = print):
        assert_destination(environment, base_url, server=server or "",
                           account_id=account_id if account_id is not None else int(
                               getattr(client, "account_id", 0) or 0),
                           expected_server=expected_server,
                           expected_account_id=expected_account_id)
        self.client = client
        self.environment = environment
        self.base_url = base_url
        self.symbol = symbol
        self.confirmed_contract_units = confirmed_contract_units
        self.account_id = account_id if account_id is not None else int(
            getattr(client, "account_id", 0) or 0)
        self.log = log
        self._spec: BrokerSpec | None = None
        #: Why the configured account could not be confirmed, if it could not.
        #: Carried into the specification so an unconfirmed destination stops
        #: the executor instead of silently trading a different account.
        self._account_pin_problem: str | None = None
        #: The edge breaker. A streak of consecutive refusals from the broker's
        #: gateway, and the moment it opened. ``time.monotonic()`` because a
        #: wall clock that jumps backwards must not extend a block.
        self._edge_streak = 0
        self._edge_open_until = 0.0
        #: Values that must never survive into an error message. Populated by
        #: the factory from the credentials it used; empty means the scrubber
        #: can only catch ``key=value`` shapes, not a bare secret in a URL.
        self._secrets = tuple(secret for secret in secrets if secret)

    # -- internals --------------------------------------------------------

    def _scrub(self, text: str) -> str:
        return _scrub(text, *self._secrets)

    def _fail(self, exc: Exception, what: str) -> BrokerError:
        return BrokerError(f"{what} failed: {self._scrub(f'{type(exc).__name__}: {exc}')}")

    # -- the edge breaker -------------------------------------------------

    def _edge_guard(self) -> None:
        """Refuse to call the broker while the breaker is open.

        A firewall that is refusing us does not stop refusing because we asked
        again. Waiting is not lost time: during a burst of signal copies it is
        the difference between one clean refusal and a dozen more requests that
        make the block last longer.
        """
        remaining = self._edge_open_until - time.monotonic()
        if remaining > 0:
            raise BrokerError(
                f"the broker's gateway has refused {self._edge_streak} consecutive "
                f"requests; backing off for {remaining:.0f}s before trying again")

    def _edge_ok(self) -> None:
        self._edge_streak = 0
        self._edge_open_until = 0.0

    def _edge_fail(self) -> None:
        self._edge_streak += 1
        if self._edge_streak >= EDGE_BREAKER_AFTER:
            cooldown = EDGE_COOLDOWN_S * min(self._edge_streak - 1, EDGE_COOLDOWN_CAP)
            self._edge_open_until = time.monotonic() + cooldown
            self.log(f"broker gateway refused {self._edge_streak} consecutive "
                     f"requests; backing off for {cooldown:.0f}s")

    def _read(self, call: Callable[[], Any], what: str) -> Any:
        """Run an idempotent read, repeating it through a throttled edge.

        A read is safe to repeat; the only cost of doing it twice is time. What
        is not safe is accepting the first failure, because a quote or an
        equity that could not be read becomes a refused signal - which is
        indistinguishable, on the dashboard, from a signal that was wrong.
        """
        self._edge_guard()
        last: Exception | None = None
        for attempt in range(1, READ_ATTEMPTS + 1):
            try:
                result = call()
            except Exception as exc:
                last = exc
                if not is_transient(exc):
                    break
                self._edge_fail()
                if attempt == READ_ATTEMPTS:
                    break
                time.sleep(READ_BACKOFF_S * attempt)
            else:
                self._edge_ok()
                return result
        assert last is not None
        raise self._fail(last, what) from last

    def _order_by_strategy(self, strategy_id: str) -> tuple[str, int | None]:
        """Did anything for this strategy already land at the broker?

        Returns ``(state, order_id)`` where state is one of ``found_order``,
        ``found_position``, ``absent`` or ``unreadable``. The last two must not
        be confused: "absent" permits a retry, "unreadable" does not, because
        sending a second order on the strength of an unreadable feed is how one
        signal becomes two positions.
        """
        try:
            for order in self.orders(history=True):
                if order.strategy_id == strategy_id:
                    return "found_order", int(order.id)
            for position in self.positions():
                if position.strategy_id == strategy_id:
                    return "found_position", None
        except Exception:
            return "unreadable", None
        return "absent", None


    # -- reads ------------------------------------------------------------

    def spec(self) -> BrokerSpec:
        """Resolve and verify the instrument and account specification.

        Every value comes from the broker. The only thing that is *not* from
        the broker is ``confirmed_contract_units``, which is the number a human
        checked against the broker's own published specification; it is used
        to cross-check the broker's answer, never to replace it.
        """
        if self._spec is not None:
            return self._spec

        try:
            instrument_id = int(self.client.get_instrument_id_from_symbol_name(self.symbol))
        except Exception as exc:
            raise self._fail(exc, f"resolving the instrument id for {self.symbol}") from exc
        if instrument_id <= 0:
            raise BrokerError(
                f"the broker did not resolve an instrument id for {self.symbol}")

        try:
            details = self.client.get_instrument_details(instrument_id) or {}
        except Exception as exc:
            raise self._fail(exc, f"reading the instrument details for {self.symbol}") from exc
        try:
            route_id = str(self.client.get_trade_route_id(instrument_id) or "")
        except Exception as exc:
            raise self._fail(exc, f"resolving the trade route id for {self.symbol}") from exc
        if not route_id:
            raise BrokerError(f"the broker returned no trade route id for {self.symbol}")

        account_number = self._resolve_account_number()

        # lotSize is the broker's contract size: how many units one lot buys.
        units = _as_float(details.get("lotSize"))
        lot_step = _as_float(details.get("lotStep"))
        min_lot = _as_float(details.get("minLot"))
        max_lot = _as_float(details.get("maxLot"))
        tick_size = _as_float(_first_tick_size(details.get("tickSize"))) or 0.0
        symbol_status = str(details.get("symbolStatus") or "")

        reason: str | None = None
        if self._account_pin_problem:
            reason = self._account_pin_problem
        elif units is None or units <= 0:
            reason = "the broker did not report a contract size (lotSize)"
        elif lot_step is None or lot_step <= 0:
            reason = "the broker did not report a quantity step (lotStep)"
        elif min_lot is None or min_lot <= 0:
            reason = "the broker did not report a minimum quantity (minLot)"
        elif max_lot is None or max_lot < min_lot:
            reason = "the broker did not report a usable maximum quantity (maxLot)"
        elif not route_id:
            reason = "the broker did not report a trade route id"
        elif account_number <= 0:
            reason = "the broker did not report an account number"
        elif self.confirmed_contract_units is None:
            reason = (
                "the contract size has not been confirmed by a human "
                "(MIRROR_CONTRACT_UNITS_CONFIRMED is not set)"
            )
        elif abs(float(self.confirmed_contract_units) - units) > 1e-9:
            reason = (
                f"the broker reports a contract size of {units:g} but "
                f"{float(self.confirmed_contract_units):g} was confirmed; "
                "the two disagree, so the specification is unconfirmed"
            )
        elif symbol_status and symbol_status.upper() != "FULLY_OPEN":
            reason = f"the broker reports the symbol status {symbol_status!r}"

        spec = BrokerSpec(
            environment=self.environment,
            base_url=self.base_url,
            account_id=self.account_id,
            account_number=account_number,
            symbol=self.symbol,
            instrument_id=instrument_id,
            trade_route_id=route_id,
            contract_units_per_lot=units or 0.0,
            lot_step=lot_step or 0.0,
            min_lot=min_lot or 0.0,
            max_lot=max_lot or 0.0,
            tick_size=tick_size,
            symbol_status=symbol_status,
            confirmed_contract_units=self.confirmed_contract_units,
            verified=reason is None,
            unconfirmed_reason=reason,
        )
        self._spec = spec
        if reason:
            self.log(f"broker specification is not verified: {reason}")
        return spec

    def _resolve_account_number(self) -> int:
        """The account number, confirmed against the broker's account list.

        The account list at ``GET /trade/accounts`` does **not** carry
        ``accNum``; it carries the account id, the name, the currency and the
        trading rules. The number that the ``accNum`` header needs is resolved
        by the SDK at login from the fuller account table, so the id is matched
        here and the SDK's value is used once the match confirms it is the
        right account.

        A configured pin that matches nothing is a refusal, not a fallback.
        Falling back to the SDK's default is silent, and on 2026-12-05 the
        pinned account had been removed from the login while two others
        remained: the running process still held account 1, and a fresh login
        resolved account 2 with a balance twenty times larger. A copier that
        trades an account nobody selected is worse than one that will not
        start, so a missing pin is reported through the specification.
        """
        self._account_pin_problem = None
        matched = False
        seen: list[str] = []
        try:
            accounts = self.client.get_trade_accounts() or []
        except Exception:
            accounts = []
        for account in accounts:
            try:
                identifier = int(account.get("id", 0))
            except (TypeError, ValueError):
                continue
            seen.append(str(identifier))
            if identifier != int(self.account_id):
                continue
            matched = True
            number = _opt_int(account.get("accNum"))
            if number and number > 0:
                return number
            break
        if not matched and self.account_id:
            self._account_pin_problem = (
                f"the configured account id {self.account_id} is not one of the "
                f"broker's accounts ({', '.join(seen) or 'none listed'}); the SDK "
                "default is not used in its place")
            return 0
        number = _opt_int(getattr(self.client, "acc_num", 0))
        if number and number > 0:
            return number
        return 0

    def account_state(self) -> dict:
        """The account's balances, as the broker reports them."""
        return dict(self._read(lambda: self.client.get_account_state() or {},
                               "reading the account state"))

    def equity(self) -> float:
        """The equity used for sizing, from the broker rather than from config.

        ``projectedBalance`` is the balance plus open P&L, which is what a new
        trade's risk should be measured against. ``balance`` is the fallback
        when the broker omits it.
        """
        state = self.account_state()
        for key in ("projectedBalance", "equity", "balance"):
            value = _as_float(state.get(key))
            if value is not None and value > 0:
                return float(value)
        return 0.0

    def quote(self) -> BrokerQuote:
        """Both sides of the book, from one response.

        The SDK's ``get_latest_bid_price`` and ``get_latest_asking_price`` each
        call the same ``/trade/quotes`` endpoint and pick a different field out
        of the same answer. Reading them separately was two identical requests
        for one piece of information, and worse, the market could move between
        them - which is exactly what a crossed book (bid above ask) is, and it
        blocked a real signal at 10:11 on 2026-11-17. One response cannot
        disagree with itself.
        """
        spec = self.spec()
        quotes = self._read(lambda: self.client.get_quotes(spec.instrument_id),
                            "reading the quote")
        bid = _as_float((quotes or {}).get("bp"))
        ask = _as_float((quotes or {}).get("ap"))
        if bid is None or ask is None or bid <= 0 or ask <= 0:
            raise BrokerError(
                f"the broker's quote came back without both sides "
                f"(bid {bid!r}, ask {ask!r}); no price can be trusted from it")
        return BrokerQuote(bid=bid, ask=ask, quoted_at=datetime.now(timezone.utc))

    def positions(self) -> list[BrokerPosition]:
        frame = self._read(lambda: self.client.get_all_positions(),
                           "reading positions")
        out: list[BrokerPosition] = []
        rows = _iter_rows(frame)
        if rows is None:
            raise BrokerError(
                "the broker's position feed was not a readable table, so it is "
                "unknown whether any position is open")
        for _, row in rows:
            try:
                out.append(BrokerPosition(
                    id=int(row.get("id", 0)),
                    instrument_id=int(row.get("tradableInstrumentId", 0) or 0),
                    side=str(row.get("side", "") or ""),
                    qty=float(row.get("qty", 0) or 0),
                    avg_price=float(row.get("avgPrice", 0) or 0),
                    stop_loss_id=_opt_int(row.get("stopLossId")),
                    take_profit_id=_opt_int(row.get("takeProfitId")),
                    strategy_id=str(row.get("strategyId", "") or "") or None,
                    unrealized_pl=float(row.get("unrealizedPl", 0) or 0),
                ))
            except (TypeError, ValueError):
                continue
        return out

    def orders(self, *, history: bool = False) -> list[BrokerOrder]:
        frame = self._read(lambda: self.client.get_all_orders(history=history),
                           "reading orders")
        out: list[BrokerOrder] = []
        rows = _iter_rows(frame)
        if rows is None:
            raise BrokerError(
                "the broker's order feed was not a readable table, so it is "
                "unknown whether this trade already has an order")
        for _, row in rows:
            try:
                out.append(BrokerOrder(
                    id=int(row.get("id", 0)),
                    instrument_id=int(row.get("tradableInstrumentId", 0) or 0),
                    side=str(row.get("side", "") or ""),
                    qty=float(row.get("qty", 0) or 0),
                    status=str(row.get("status", "") or ""),
                    type=str(row.get("type", "") or ""),
                    filled_qty=float(row.get("filledQty", 0) or 0),
                    avg_price=float(row.get("avgPrice", 0) or 0),
                    price=float(row.get("price", 0) or 0),
                    position_id=_opt_int(row.get("positionId")),
                    stop_loss=_opt_float(row.get("stopLoss")),
                    take_profit=_opt_float(row.get("takeProfit")),
                    stop_price=_opt_float(row.get("stopPrice")),
                    strategy_id=str(row.get("strategyId", "") or "") or None,
                    created_at=_epoch_ms_to_dt(row.get("createdDate")),
                ))
            except (TypeError, ValueError):
                continue
        return out

    # -- writes -----------------------------------------------------------

    def place_market(self, *, qty: float, side: str, stop_loss: float,
                     take_profit: float, strategy_id: str) -> OrderAck:
        """Place a market order with the broker-side stop and final target.

        The stop and the final take profit are attached to the *order*, so they
        exist at the broker from the moment the position exists. A monitoring
        outage between the fill and the first management tick therefore cannot
        leave the position naked.
        """
        spec = self.spec()
        if not spec.verified:
            raise BrokerRefused(
                f"the broker specification is not verified: {spec.unconfirmed_reason}")
        if side not in {"buy", "sell"}:
            raise BrokerError(f"invalid side {side!r}")
        if qty <= 0:
            raise BrokerError(f"invalid quantity {qty!r}")

        request = {
            "qty": qty,
            "side": side,
            "type": "market",
            "validity": "IOC",
            "tradableInstrumentId": spec.instrument_id,
            "routeId": spec.trade_route_id,
            "stopLoss": stop_loss,
            "stopLossType": "absolute",
            "takeProfit": take_profit,
            "takeProfitType": "absolute",
            "strategyId": strategy_id,
        }
        # Checked after the request is built, so a blocked gateway comes back
        # as an unanswered order rather than an exception: an order sent into a
        # refusing edge is not refused by a risk limit and not refused by the
        # broker's engine. It is noise, and noise is what turns a temporary
        # block into a permanent one.
        try:
            self._edge_guard()
        except BrokerError as exc:
            return OrderAck(accepted=False, order_id=None,
                            detail=self._scrub(str(exc)), request=request)
        try:
            order_id = self.client.create_order(
                instrument_id=spec.instrument_id,
                quantity=qty,
                side=side,
                type_="market",
                validity="IOC",
                stop_loss=stop_loss,
                stop_loss_type="absolute",
                take_profit=take_profit,
                take_profit_type="absolute",
                strategy_id=strategy_id,
            )
        except Exception as exc:
            detail = self._scrub(f"{type(exc).__name__}: {exc}")
            if not is_transient(exc):
                return OrderAck(accepted=False, order_id=None, detail=detail,
                                request=request)
            self._edge_fail()
            # The edge refused the *response*. It may or may not have refused
            # the *order*, so ask before sending again: look for our strategy
            # id on the broker. Only a definite "nothing there" permits a
            # second send, because a duplicate is a second position on one
            # signal, which is worse than a missed one.
            landed, landed_id = self._order_by_strategy(strategy_id)
            if landed == "unreadable":
                return OrderAck(
                    accepted=False, order_id=None,
                    detail=(f"{detail}; the broker could not be read afterwards, so "
                            "the order is not being resent - a duplicate would be a "
                            "second position on one signal"),
                    request=request)
            if landed != "absent":
                return OrderAck(accepted=True, order_id=landed_id,
                                detail="accepted (found on the broker after a "
                                       "refused response)",
                                request=request)
            time.sleep(READ_BACKOFF_S * 2)
            try:
                order_id = self.client.create_order(
                    instrument_id=spec.instrument_id,
                    quantity=qty,
                    side=side,
                    type_="market",
                    validity="IOC",
                    stop_loss=stop_loss,
                    stop_loss_type="absolute",
                    take_profit=take_profit,
                    take_profit_type="absolute",
                    strategy_id=strategy_id,
                )
            except Exception as second:
                return OrderAck(accepted=False, order_id=None,
                                detail=self._scrub(
                                    f"{type(second).__name__}: {second}"),
                                request=request)
        if order_id is None:
            return OrderAck(accepted=False, order_id=None,
                            detail="the broker returned no order id", request=request)
        self._edge_ok()
        return OrderAck(accepted=True, order_id=int(order_id),
                        detail="accepted", request=request)

    def modify_position(self, *, position_id: int, stop_loss: float | None = None,
                        take_profit: float | None = None) -> bool:
        """Change the attached stop and/or target of an open position."""
        if stop_loss is None and take_profit is None:
            raise BrokerError("a position modification needs a stop loss or a take profit")
        params: dict[str, Any] = {}
        if stop_loss is not None:
            params["stopLoss"] = float(stop_loss)
        if take_profit is not None:
            params["takeProfit"] = float(take_profit)
        try:
            return bool(self.client.modify_position(int(position_id), params))
        except Exception as exc:
            raise self._fail(exc, f"modifying position {position_id}") from exc

    def close_quantity(self, *, position_id: int, qty: float) -> bool:
        """Reduce a position by ``qty``; ``qty=0`` closes it entirely."""
        try:
            return bool(self.client.close_position(position_id=int(position_id),
                                                   close_quantity=float(qty)))
        except Exception as exc:
            raise self._fail(exc, f"closing {qty} of position {position_id}") from exc


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _as_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _opt_float(value: Any) -> float | None:
    result = _as_float(value)
    return result


def _opt_int(value: Any) -> int | None:
    try:
        if value is None:
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _first_tick_size(value: Any) -> Any:
    """The tick size arrives as a list of ranges."""
    if isinstance(value, list) and value:
        first = value[0]
        if isinstance(first, dict):
            return first.get("tickSize")
    return None


def _iter_rows(frame: Any) -> list[tuple[Any, Any]] | None:
    """Iterate a pandas frame as dicts.

    ``None`` means the response was not a readable table at all, which is not
    the same as an empty one. Returning ``[]`` for both let a broken or absent
    feed read as "the broker holds nothing": a live position would then be
    written off as closed, and a missing order feed as "no order here" - the
    two states that have already caused real damage in this project.
    """
    if frame is None:
        return None
    try:
        if getattr(frame, "empty", False):
            return []
        return list(frame.iterrows())
    except AttributeError:
        return None


def tradelocker_gateway_from_env(*, symbol: str = "XAUUSD",
                                 confirmed_contract_units: float | None = None,
                                 expected_server: str | None = None,
                                 expected_account_id: int | None = None,
                                 log: Callable[[str], None] = print) -> TradeLockerGateway:
    """Build the gateway from the backend environment.

    Credentials are read from the settings object and never returned, logged
    or stored. ``expected_server`` and ``expected_account_id`` pin the
    destination; when they are set, a mismatch is refused before any call.
    """
    from rade.config.settings import get_settings

    settings = get_settings()
    base_url = settings.tradelocker_base_url
    assert_destination(settings.tradelocker_env, base_url,
                       server=settings.tradelocker_server,
                       account_id=settings.tradelocker_account_id,
                       expected_server=expected_server,
                       expected_account_id=expected_account_id)

    from tradelocker import TLAPI

    client = TLAPI(
        environment=base_url,
        username=settings.tradelocker_email,
        password=settings.tradelocker_password,
        server=settings.tradelocker_server,
        account_id=settings.tradelocker_account_id,
        log_level="error",
    )
    gateway = TradeLockerGateway(
        client,
        environment=settings.tradelocker_env,
        base_url=base_url,
        symbol=symbol,
        confirmed_contract_units=confirmed_contract_units,
        account_id=settings.tradelocker_account_id,
        server=settings.tradelocker_server,
        expected_server=expected_server,
        expected_account_id=expected_account_id,
        secrets=(settings.tradelocker_email, settings.tradelocker_password),
        log=log,
    )
    return gateway
