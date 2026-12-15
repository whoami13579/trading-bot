"""DEMO order test: buy 100 EURUSD on Capital.com DEMO and verify the resulting position.

Run it with:  uv run test.py

This places a real market order on your Capital.com DEMO account (demo funds, no real
money). It is not an offline unit test or a read-only connection check. It always uses
DEMO, EURUSD, BUY and size 100, submits at most one order, never retries it and never
closes anything. A successful run leaves the new position open for you to inspect.

Exit codes:
  0  SUCCESS  the purchase and the open position were verified
  1  FAILED   the test failed; the evidence shows no position was opened by it
  2  UNKNOWN  the order may have been executed: check your DEMO account before retrying
"""

import argparse
from decimal import Decimal
import logging
from types import SimpleNamespace

from trading_bot.api.client import TradingApi
from trading_bot.api.demo_transport import DemoTransport
from trading_bot.api.network_errors import TradingUnavailable
from trading_bot.config.trading_config import DEMO_URL
from trading_bot.risk.confirmations import confirm, identifier, positions
from trading_bot.risk.legacy_demo import verify_owned_position, verify_same_account
from trading_bot.risk.live_risk import IntegrationError, number, require, validate_market
from trading_bot.tools.order_diagnostics import capture_error_codes, diagnose

SYMBOL, DIRECTION, SIZE = "EURUSD", "BUY", 100
SUCCESS, FAILED, UNKNOWN = 0, 1, 2
# A failure in which the connection was never opened: the order cannot have arrived.
NOT_DELIVERED = ("dns_resolution_failed", "connection_timeout")
# Documented broker codes (trading_bot.api.errors) with which Capital.com refuses the
# request itself: with one of these the order was not accepted. Any other answer to the
# order, including HTTP 408, 429 or another 4xx without one of these codes, is UNKNOWN.
REFUSED_ORDER_CODES = frozenset({"error.invalid.amount", "error.not-found.epic", "error.null.epic",
                                 "error.too-many.requests"})


def existing_exposure(rows, record):
    """(epic, dealId) of each existing position or working order.

    Every row must name its instrument and its deal: one that does not could be EURUSD,
    so it stops the test before the order (it is never taken to be unrelated).
    """
    require(isinstance(rows, list), "existing_exposure_unverifiable")
    found = []
    for row in rows:
        data = row.get(record) if isinstance(row, dict) else None
        holder = row.get("market") if record == "position" and isinstance(row, dict) else data
        epic = holder.get("epic") if isinstance(holder, dict) else None
        deal_id = data.get("dealId") if isinstance(data, dict) else None
        try:
            identifier(deal_id)
        except IntegrationError:
            raise IntegrationError("existing_exposure_unverifiable") from None
        require(isinstance(epic, str) and epic != "" and epic == epic.strip(), "existing_exposure_unverifiable")
        found.append((epic, deal_id))
    require(len({deal_id for _, deal_id in found}) == len(found), "existing_exposure_unverifiable")
    return found


def buy_and_verify(context, transport):
    """Buy 100 EURUSD once on DEMO and verify it. Returns the verified account."""
    api = TradingApi(environment="demo", auto_authenticate=False)  # Reads .env only.
    require(api.environment == "demo" and api.BASE_URL == DEMO_URL, "demo_endpoint_required")

    context["stage"] = "authentication"
    require(api.createNewSession() is not None, "authentication_failed")

    context["stage"] = "account"
    account = api.verify_account_environment()  # Active, enabled DEMO CFD account; never switched.
    verified = {"account_id": account["accountId"]}

    context["stage"] = "market"
    minimum, market = validate_market(api.getSingleMarketDetails(SYMBOL))
    context["market"] = market
    require(market["tradeable"], "market_closed")
    require(minimum <= SIZE <= Decimal(market["maximum_size"])
            and (SIZE - minimum) % Decimal(market["size_increment"]) == 0, "order_size_not_allowed")

    context["stage"] = "exposure"  # The BUY must not close, reduce or join an existing position.
    existing = existing_exposure(positions(api), "position")
    require(not any(epic.upper() == SYMBOL for epic, _ in existing), "eurusd_position_exists")
    working = api.getAllWorkingOrders()
    require(isinstance(working, dict), "invalid_working_orders_response")
    orders = existing_exposure(working.get("workingOrders"), "workingOrderData")
    require(not any(epic.upper() == SYMBOL for epic, _ in orders), "eurusd_working_order_exists")
    existing_ids = {deal_id for _, deal_id in existing}
    verify_same_account(api, verified)
    # Read-only checks cannot lock the account: another program could still open EURUSD
    # exposure between here and the order.

    context["stage"] = "submission"
    transport.open_size = SIZE
    # DemoTransport sends exactly one POST /positions, and only while this stage is set.
    transport.journal = SimpleNamespace(data={"stage": "open_submitting"})
    result, status = api.createPosition(SYMBOL, DIRECTION, SIZE)
    transport.journal.data["stage"] = "open_submitted"
    require(status == 200, "order_submission_not_acknowledged")
    reference = context["deal_reference"] = identifier(result.get("dealReference"))

    context["stage"] = "confirmation"  # A reference is not proof of execution.
    confirmation = confirm(api, reference, transport)  # 5 reads at most.
    if confirmation.get("dealStatus") in ("ACCEPTED", "REJECTED"):
        context["deal_status"] = confirmation["dealStatus"]  # Nothing else of it reaches the diagnosis.
    if confirmation.get("dealStatus") == "REJECTED":
        context["rejected"] = True
        raise IntegrationError("order_rejected")
    require(confirmation.get("dealStatus") == "ACCEPTED", "confirmation_not_accepted")
    require(confirmation.get("epic") == SYMBOL and confirmation.get("direction") == DIRECTION
            and number(confirmation.get("size")) == SIZE, "confirmation_mismatch")
    affected = confirmation.get("affectedDeals")
    require(isinstance(affected, list) and len(affected) == 1 and affected[0].get("status") == "OPENED",
            "position_ownership_unproven")
    deal_id = context["deal_id"] = identifier(affected[0].get("dealId"))  # Not the order's dealId.
    require(deal_id not in existing_ids, "position_ownership_unproven")

    context["stage"] = "position"
    transport.owned_deal_id = deal_id  # Allows reading this one position, nothing else.
    verify_same_account(api, verified)
    position = api.getsinglePosition(deal_id)
    require(isinstance(position, dict), "position_not_found")
    verify_owned_position(position, deal_id, Decimal(SIZE))
    return account


def report_failure(context, error, transport):
    """Decide FAILED or UNKNOWN from the evidence, then print the automatic diagnosis."""
    if isinstance(error, IntegrationError) and str(error) == "http_request_failed" and transport.calls:
        last = transport.calls[-1]  # DemoTransport stopped on this response.
        context.update(http_status=last["http_status"], auth_error=last.get("error_category"),
                       broker_code=transport.last_error_code)
        if (context["stage"] == "submission" and (last["method"], last["path"]) == ("POST", "/api/v1/positions")
                and 400 <= last["http_status"] < 500 and last["http_status"] != 408
                and transport.last_error_code in REFUSED_ORDER_CODES):
            context["rejected"] = True  # Capital.com refused the order with a documented code.
    elif isinstance(error, TradingUnavailable):
        context.update(http_status=error.status_code, broker_code=error.broker_code)
    attempted = transport.open_attempts > 0 or context["stage"] in ("confirmation", "position")
    never_arrived = (context["stage"] == "submission" and isinstance(error, TradingUnavailable)
                     and error.reason in NOT_DELIVERED)
    context["order_sent"] = attempted and not never_arrived
    outcome = FAILED if not context["order_sent"] or context.get("rejected") else UNKNOWN
    try:
        diagnosis = diagnose(context, error)
    except Exception:
        diagnosis = None  # The outcome above stands; only the explanation is lost.

    if outcome == UNKNOWN:
        print("UNKNOWN: Order execution could not be confirmed.")
        print("Reason: " + (" ".join(filter(None, diagnosis[:2])) if diagnosis else "Automatic diagnosis failed."))
        print("The order may have been executed.")
        print("Check your DEMO account before running this test again.")
        return UNKNOWN
    print(f"FAILED: {diagnosis.headline}" if diagnosis
          else f"FAILED: The test stopped at the {context['stage']} step. Automatic diagnosis failed.")
    if diagnosis and diagnosis.reason:
        print(f"Reason: {diagnosis.reason}")
    if diagnosis and diagnosis.suggestion:
        print(f"Suggestion: {diagnosis.suggestion}")
    print("Capital.com rejected the order; no position was opened." if context.get("rejected")
          else "The order never reached Capital.com." if attempted else "No order was submitted.")
    return FAILED


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    # Exit code 2 means UNKNOWN here, so a usage error exits 1: nothing was submitted.
    parser.error = lambda message: parser.exit(FAILED, f"{parser.format_usage()}{parser.prog}: error: {message}\n")
    parser.parse_args(argv)  # Only --help; any other argument is rejected before .env is read.

    context = {"stage": "configuration"}
    logger = logging.getLogger("trading_bot")
    level = logger.level
    logger.setLevel(logging.CRITICAL)  # The diagnosis replaces the client's transport warnings.
    try:
        with DemoTransport(execute=True) as transport:  # Refuses every host but Capital.com DEMO.
            capture_error_codes(transport)
            try:
                account = buy_and_verify(context, transport)
            except BaseException as error:  # TradingUnavailable and KeyboardInterrupt too.
                return report_failure(context, error, transport)
    finally:
        logger.setLevel(level)
    print(f"SUCCESS: Successfully bought {SIZE} {SYMBOL}.")
    print("Environment: DEMO")
    print(f"Account: ****{account['accountId'][-4:]}")
    print("Position: OPEN (left open for you to inspect; close it in Capital.com when done)")
    return SUCCESS


if __name__ == "__main__":
    raise SystemExit(main())
