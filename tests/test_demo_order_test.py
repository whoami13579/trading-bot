"""Offline tests of test.py, the DEMO-only BUY 100 EURUSD order test (issue #20).

The real TradingApi, DemoTransport and confirmation helpers run unchanged. Only the
final transport (requests' Session.send) is replaced by a fake Capital.com DEMO broker,
so every test sees the actual method, host, path and order payload. Nothing is sent.

Capital.com does not publish its full list of rejection codes. Fixtures that need one
use a token naming the cause; the diagnosis must come from that token, never a guess.
"""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import ast
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import runpy
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import requests

from trading_bot.api.client import TradingApi
from trading_bot.api.network_errors import TradingUnavailable
from trading_bot.config import trading_config
from trading_bot.config.trading_config import ConfigurationError, LIVE_URL
from trading_bot.risk.live_risk import IntegrationError
from trading_bot.tools import order_diagnostics
from trading_bot.tools.order_diagnostics import Diagnosis, diagnose

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("demo_order_test_script", ROOT / "test.py")
SCRIPT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SCRIPT)  # A guarded import: nothing runs.

DEMO_HOST = "demo-api-capital.backend-capital.com"
ACCOUNT = "fixture-demo-account-4821"
REFERENCE = "o_fixture-reference-0001"
ORDER_DEAL_ID = "fixture-order-0001"
DEAL_ID = "fixture-position-0001"
CREDENTIALS = {"X-CAP-API-KEY": "fixture-api-key-SECRET", "identifier": "fixture-login-SECRET",
               "password": "fixture-password-SECRET"}
TOKENS = {"CST": "fixture-cst-SECRET", "X-SECURITY-TOKEN": "fixture-security-SECRET"}
ORDER_PAYLOAD = {"epic": "EURUSD", "direction": "BUY", "size": 100, "guaranteedStop": False}
SUCCESS_OUTPUT = (
    "SUCCESS: Successfully bought 100 EURUSD.\n"
    "Environment: DEMO\n"
    "Account: ****4821\n"
    "Position: OPEN (left open for you to inspect; close it in Capital.com when done)\n"
)
UNKNOWN_TAIL = "The order may have been executed.\nCheck your DEMO account before running this test again.\n"


def reply(status, body=None, headers=None):
    response = requests.Response()
    response.status_code = status
    response._content = b"" if body is None else json.dumps(body).encode()
    response.headers["Content-Type"] = "application/json"
    response.headers.update(headers or {})
    response.encoding = "utf-8"
    return response


def market(status="TRADEABLE", minimum=1):
    return {"instrument": {"epic": "EURUSD", "type": "CURRENCIES"},
            "snapshot": {"marketStatus": status, "marketModes": ["REGULAR"]},
            "dealingRules": {"minDealSize": {"value": minimum, "unit": "AMOUNT"},
                             "maxDealSize": {"value": 1000000, "unit": "AMOUNT"},
                             "minSizeIncrement": {"value": 1, "unit": "AMOUNT"},
                             "marketOrderPreference": "AVAILABLE_DEFAULT_OFF"}}


def confirmation(**changes):
    value = {"dealReference": REFERENCE, "dealStatus": "ACCEPTED", "status": "OPEN", "reason": "SUCCESS",
             "epic": "EURUSD", "direction": "BUY", "size": 100, "dealId": ORDER_DEAL_ID,
             "affectedDeals": [{"dealId": DEAL_ID, "status": "OPENED"}]}
    value.update(changes)
    return value


def position(deal_id=DEAL_ID, epic="EURUSD", direction="BUY", size=100):
    return {"position": {"dealId": deal_id, "direction": direction, "size": size},
            "market": {"epic": epic}}


def dns_error():
    error = requests.exceptions.ConnectionError("fixture")
    error.__cause__ = socket.gaierror(-2, "fixture")
    return error


def sequence(*items):
    """Successive replies for one route; the last one repeats."""
    items = list(items)
    return lambda: items.pop(0) if len(items) > 1 else items[0]


class Broker:
    """Capital.com DEMO stand-in at the requests transport boundary."""

    def __init__(self):
        self.requests = []
        self.routes = {
            ("POST", "/api/v1/session"): reply(200, {"hasActiveDemoAccounts": True, "currentAccountId": ACCOUNT},
                                               TOKENS),
            ("GET", "/api/v1/session"): reply(200, {"accountId": ACCOUNT}),
            ("GET", "/api/v1/accounts"): reply(200, {"accounts": [
                {"accountId": ACCOUNT, "status": "ENABLED", "accountType": "CFD"}]}),
            ("GET", "/api/v1/markets/EURUSD"): reply(200, market()),
            ("GET", "/api/v1/positions"): reply(200, {"positions": []}),
            ("GET", "/api/v1/workingorders"): reply(200, {"workingOrders": []}),
            ("POST", "/api/v1/positions"): reply(200, {"dealReference": REFERENCE}),
            ("GET", f"/api/v1/confirms/{REFERENCE}"): reply(200, confirmation()),
            ("GET", f"/api/v1/positions/{DEAL_ID}"): reply(200, position()),
        }

    def send(self, session, request, **kwargs):
        url = urlsplit(request.url)
        body = json.loads(request.body) if request.body else None
        self.requests.append((request.method, url.hostname, url.path, body))
        route = self.routes.get((request.method, url.path), reply(404, {"errorCode": "error.not-found.dealId"}))
        result = route() if callable(route) else route
        if isinstance(result, BaseException):
            raise result
        # A fresh copy each time: requests consumes the body of a response.
        return reply(result.status_code, json.loads(result.content) if result.content else None,
                     dict(result.headers))

    def count(self, method, path):
        return sum((m, p) == (method, path) for m, _, p, _ in self.requests)

    @property
    def orders(self):
        return [r for r in self.requests if r[:1] == ("POST",) and r[2] == "/api/v1/positions"]


class DemoOrderTestCase(unittest.TestCase):
    def run_script(self, broker=None, argv=(), credentials=CREDENTIALS, extra=()):
        broker = broker or Broker()
        stdout, stderr = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(patch.object(requests.sessions.Session, "send", broker.send))
            stack.enter_context(patch("trading_bot.api.client.load_credentials",
                                               side_effect=credentials if isinstance(credentials, Exception)
                                               else None, return_value=credentials))
            stack.enter_context(patch("trading_bot.api.rate_limits.throttle"))
            self.sleep = stack.enter_context(patch("time.sleep"))
            self.diagnose = stack.enter_context(patch.object(SCRIPT, "diagnose", wraps=diagnose))
            for item in extra:
                stack.enter_context(item)
            stack.enter_context(redirect_stdout(stdout))
            stack.enter_context(redirect_stderr(stderr))
            code = SCRIPT.main(list(argv))
        output = stdout.getvalue() + stderr.getvalue()
        # Every scenario: DEMO only, at most one order, nothing closed or changed, nothing leaked.
        for method, host, path, _ in broker.requests:
            self.assertEqual(host, DEMO_HOST)
            self.assertIn(method, ("GET", "POST"))
            if method == "POST":
                self.assertIn(path, ("/api/v1/session", "/api/v1/positions"))
        self.assertLessEqual(len(broker.orders), 1)
        self.assertLessEqual(broker.count("POST", "/api/v1/session"), 1)
        for order in broker.orders:
            self.assertEqual(order[3], ORDER_PAYLOAD)
        for secret in (*CREDENTIALS.values(), *TOKENS.values(), "SECRET", ACCOUNT):
            self.assertNotIn(secret, output)
        self.assertNotIn("Traceback", output)
        return code, stdout.getvalue(), broker

    def assert_failed(self, broker=None, *, orders=0, **kwargs):
        code, output, broker = self.run_script(broker, **kwargs)
        self.assertEqual(code, 1, output)
        self.assertTrue(output.startswith("FAILED: "), output)
        self.assertNotIn("SUCCESS", output)
        self.assertEqual(len(broker.orders), orders)
        self.diagnose.assert_called_once()
        return output, broker


class SuccessTests(DemoOrderTestCase):
    def test_successful_buy_is_confirmed_and_verified_with_one_order(self):
        code, output, broker = self.run_script()
        self.assertEqual(code, 0)
        self.assertEqual(output, SUCCESS_OUTPUT)
        self.assertEqual(broker.orders, [("POST", DEMO_HOST, "/api/v1/positions", ORDER_PAYLOAD)])
        self.assertEqual([(m, p) for m, _, p, _ in broker.requests], [
            ("POST", "/api/v1/session"), ("GET", "/api/v1/session"), ("GET", "/api/v1/accounts"),
            ("GET", "/api/v1/markets/EURUSD"), ("GET", "/api/v1/positions"), ("GET", "/api/v1/workingorders"),
            ("GET", "/api/v1/session"), ("POST", "/api/v1/positions"), ("GET", f"/api/v1/confirms/{REFERENCE}"),
            ("GET", "/api/v1/session"), ("GET", f"/api/v1/positions/{DEAL_ID}")])
        self.diagnose.assert_not_called()

    def test_position_is_read_by_the_affected_deal_id_not_the_order_deal_id(self):
        _, _, broker = self.run_script()
        self.assertEqual(broker.count("GET", f"/api/v1/positions/{DEAL_ID}"), 1)
        self.assertEqual(broker.count("GET", f"/api/v1/positions/{ORDER_DEAL_ID}"), 0)

    def test_pending_confirmation_followed_by_success(self):
        broker = Broker()
        broker.routes[("GET", f"/api/v1/confirms/{REFERENCE}")] = sequence(
            reply(404, {"errorCode": "error.not-found.dealReference"}),
            reply(200, confirmation(dealStatus="PENDING")), reply(200, confirmation()))
        code, output, broker = self.run_script(broker)
        self.assertEqual((code, output), (0, SUCCESS_OUTPUT))
        self.assertEqual(broker.count("GET", f"/api/v1/confirms/{REFERENCE}"), 3)
        self.assertEqual(len(broker.orders), 1)
        self.diagnose.assert_not_called()

    def test_live_like_environment_variables_never_change_the_endpoint(self):
        variables = {"REAL": "1", "ENVIRONMENT": "live", "CAPITAL_ENVIRONMENT": "LIVE", "TRADING_ENV": "live",
                     "BASE_URL": LIVE_URL, "HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"}
        code, output, broker = self.run_script(extra=[patch.dict(os.environ, variables)])
        self.assertEqual((code, output), (0, SUCCESS_OUTPUT))
        self.assertTrue(broker.requests)  # The helper already checked every host is DEMO.


class HttpOkIsNotProofTests(DemoOrderTestCase):
    def assert_unknown(self, broker, reason):
        code, output, broker = self.run_script(broker)
        self.assertEqual(code, 2)
        self.assertNotIn("SUCCESS", output)
        self.assertTrue(output.startswith("UNKNOWN: Order execution could not be confirmed.\n"), output)
        self.assertIn(reason, output)
        self.assertTrue(output.endswith(UNKNOWN_TAIL))
        self.assertEqual(len(broker.orders), 1)
        self.diagnose.assert_called_once()
        return broker

    def test_http_200_without_confirmed_execution_is_unknown_and_polling_is_bounded(self):
        broker = Broker()
        broker.routes[("GET", f"/api/v1/confirms/{REFERENCE}")] = reply(200, confirmation(dealStatus="PENDING"))
        broker = self.assert_unknown(broker, "did not arrive in time")
        self.assertEqual(broker.count("GET", f"/api/v1/confirms/{REFERENCE}"), 5)
        self.assertEqual(broker.requests[-1][2], f"/api/v1/confirms/{REFERENCE}")  # No position read or close.
        self.assertTrue(all(call.args[0] <= 1.1 for call in self.sleep.call_args_list))
        # Bounded: DemoTransport paces each request by at most 1.1 s, plus 5 confirmation waits.
        self.assertLessEqual(sum(call.args[0] for call in self.sleep.call_args_list),
                             1.1 * (len(broker.requests) + 5) + 1e-6)

    def test_confirmation_never_available_times_out_as_unknown(self):
        broker = Broker()
        broker.routes[("GET", f"/api/v1/confirms/{REFERENCE}")] = reply(404, {"errorCode": "error.not-found.dealReference"})
        broker = self.assert_unknown(broker, "did not arrive in time")
        self.assertEqual(broker.count("GET", f"/api/v1/confirms/{REFERENCE}"), 5)

    def test_missing_or_invalid_reference_after_acknowledgement_is_unknown(self):
        for body in ({}, {"dealReference": ""}, {"dealReference": "../positions"}, {"dealReference": 7}):
            with self.subTest(body=body):
                broker = Broker()
                broker.routes[("POST", "/api/v1/positions")] = reply(200, body)
                broker = self.assert_unknown(broker, "without a usable deal reference")
                self.assertEqual(broker.requests[-1][:3], ("POST", DEMO_HOST, "/api/v1/positions"))

    def test_unreadable_acknowledgement_is_unknown(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/positions")] = reply(200, ["not", "an", "object"])
        self.assert_unknown(broker, "could not be read")

    def test_wrong_position_symbol_direction_or_size_is_not_success(self):
        for name, value in (("symbol", position(epic="GBPUSD")), ("direction", position(direction="SELL")),
                            ("size", position(size=200)), ("deal", position(deal_id="fixture-other-0002"))):
            with self.subTest(mismatch=name):
                broker = Broker()
                broker.routes[("GET", f"/api/v1/positions/{DEAL_ID}")] = reply(200, value)
                self.assert_unknown(broker, "does not match the order (EURUSD, BUY, size 100)")

    def test_unreadable_position_is_unknown(self):
        broker = Broker()
        broker.routes[("GET", f"/api/v1/positions/{DEAL_ID}")] = reply(404, {"errorCode": "error.not-found.dealId"})
        self.assert_unknown(broker, "HTTP 404")

    def test_unrelated_existing_position_is_never_claimed(self):
        broker = Broker()
        existing = position(deal_id="fixture-existing-0003", epic="GBPUSD")
        broker.routes[("GET", "/api/v1/positions")] = reply(200, {"positions": [existing]})
        broker.routes[("GET", f"/api/v1/confirms/{REFERENCE}")] = reply(200, confirmation(
            affectedDeals=[{"dealId": "fixture-existing-0003", "status": "OPENED"}]))
        broker = self.assert_unknown(broker, "does not identify one newly opened position")
        self.assertEqual(broker.count("GET", "/api/v1/positions/fixture-existing-0003"), 0)

    def test_inconsistent_confirmation_is_unknown(self):
        for changes in ({"size": 200}, {"direction": "SELL"}, {"epic": "GBPUSD"}):
            with self.subTest(changes=changes):
                broker = Broker()
                broker.routes[("GET", f"/api/v1/confirms/{REFERENCE}")] = reply(200, confirmation(**changes))
                self.assert_unknown(broker, "does not match BUY 100 EURUSD")
        for changes, reason in (({"affectedDeals": []}, "one newly opened position"),
                                ({"affectedDeals": [{"dealId": DEAL_ID, "status": "AMENDED"}]}, "one newly opened"),
                                ({"dealStatus": "SOMETHING_ELSE"}, "neither ACCEPTED nor REJECTED"),
                                ({"dealReference": "o_fixture-other"}, "did not match the submitted order")):
            with self.subTest(changes=changes):
                broker = Broker()
                broker.routes[("GET", f"/api/v1/confirms/{REFERENCE}")] = reply(200, confirmation(**changes))
                self.assert_unknown(broker, reason)


class UncertainDeliveryTests(DemoOrderTestCase):
    def test_connection_failure_after_possible_submission_is_unknown_without_resubmission(self):
        for error, reason in ((requests.exceptions.ConnectionError("fixture"), "connection to Capital.com failed"),
                              (requests.exceptions.ReadTimeout("fixture"), "did not respond in time")):
            with self.subTest(error=type(error).__name__):
                broker = Broker()
                broker.routes[("POST", "/api/v1/positions")] = error
                code, output, broker = self.run_script(broker)
                self.assertEqual(code, 2)
                self.assertTrue(output.startswith("UNKNOWN: Order execution could not be confirmed.\n"))
                self.assertIn(reason, output)
                self.assertTrue(output.endswith(UNKNOWN_TAIL))
                self.assertEqual(len(broker.orders), 1)
                self.assertEqual(broker.requests[-1][2], "/api/v1/positions")  # Nothing after it.
                self.diagnose.assert_called_once()

    def test_network_failure_while_confirming_is_unknown(self):
        broker = Broker()
        broker.routes[("GET", f"/api/v1/confirms/{REFERENCE}")] = requests.exceptions.ConnectionError("fixture")
        code, output, broker = self.run_script(broker)
        self.assertEqual(code, 2)
        self.assertIn("connection to Capital.com failed", output)
        self.assertEqual(broker.count("GET", f"/api/v1/confirms/{REFERENCE}"), 1)  # No read retry.
        self.assertEqual(len(broker.orders), 1)

    def test_server_error_to_the_order_is_unknown(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/positions")] = reply(503, {})
        code, output, _ = self.run_script(broker)
        self.assertEqual(code, 2)
        self.assertIn("Reason: Capital.com server error. Capital.com returned HTTP 503.", output)

    def test_interruption_after_submission_is_unknown(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/positions")] = KeyboardInterrupt()
        code, output, _ = self.run_script(broker)
        self.assertEqual(code, 2)
        self.assertIn("The test was interrupted.", output)

    def test_client_transport_warnings_are_replaced_by_the_diagnosis(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/positions")] = requests.exceptions.ConnectionError("fixture")
        logger = logging.getLogger("trading_bot")
        before = logger.level
        stderr = io.StringIO()
        with patch("logging.lastResort", logging.StreamHandler(stderr)):
            self.run_script(broker)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(logger.level, before)

    def test_dns_failure_on_the_order_itself_never_reached_capital(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/positions")] = dns_error()
        code, output, _ = self.run_script(broker)
        self.assertEqual(code, 1)
        self.assertIn("The order never reached Capital.com.", output)


class ConfirmedFailureTests(DemoOrderTestCase):
    def test_missing_env_file(self):
        with tempfile.TemporaryDirectory() as directory:
            output, broker = self.assert_failed(credentials=None, extra=[
                patch("trading_bot.api.client.load_credentials", trading_config.load_credentials),
                patch.object(trading_config, "ROOT", Path(directory))])
        self.assertEqual(output, "FAILED: Configuration file .env was not found.\n"
                         "Reason: test.py reads credentials only from the .env file in the project folder.\n"
                         "Suggestion: Copy .env.example to .env, fill in X-CAP-API-KEY, identifier and password, "
                         "then run: chmod 600 .env\nNo order was submitted.\n")
        self.assertEqual(broker.requests, [])

    def test_placeholder_or_missing_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / ".env"
            env.write_text('X-CAP-API-KEY="your_api_key"\nidentifier="me@example.invalid"\npassword=""\n')
            env.chmod(0o600)
            output, broker = self.assert_failed(credentials=None, extra=[
                patch("trading_bot.api.client.load_credentials", trading_config.load_credentials),
                patch.object(trading_config, "ROOT", Path(directory))])
        self.assertIn("FAILED: Credentials are missing or incomplete.", output)
        self.assertEqual(broker.requests, [])

    def test_invalid_api_key_is_diagnosed_from_the_broker_code(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/session")] = reply(401, {"errorCode": "error.invalid.api.key"})
        output, broker = self.assert_failed(broker)
        self.assertEqual(output, "FAILED: Authentication rejected.\nReason: Invalid API key.\n"
                         "Suggestion: Check X-CAP-API-KEY in .env.\nNo order was submitted.\n")
        self.assertEqual(len(broker.requests), 1)  # One login, never retried.

    def test_401_without_a_recognized_code_is_not_called_an_invalid_api_key(self):
        for body in ({}, {"errorCode": "error.something.new"}, None):
            with self.subTest(body=body):
                broker = Broker()
                broker.routes[("POST", "/api/v1/session")] = reply(401, body)
                output, _ = self.assert_failed(broker)
                self.assertNotIn("Invalid API key", output)
                self.assertIn("The exact cause could not be determined.", output)

    def test_wrong_identifier_or_password(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/session")] = reply(401, {"errorCode": "error.invalid.details"})
        output, _ = self.assert_failed(broker)
        self.assertIn("Reason: Capital.com rejected the login identifier or password.", output)

    def test_dns_failure_before_submission(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/session")] = dns_error()
        output, broker = self.assert_failed(broker)
        self.assertEqual(output, "FAILED: The Capital.com DEMO address could not be resolved (DNS).\n"
                         "Suggestion: Check your internet connection, DNS, VPN or WSL network settings.\n"
                         "No order was submitted.\n")

    def test_network_categories_before_submission(self):
        for error, headline in ((requests.exceptions.ConnectTimeout("fixture"), "connection to Capital.com timed out"),
                                (requests.exceptions.SSLError("fixture"), "secure (TLS) connection"),
                                (requests.exceptions.ConnectionError("fixture"), "connection to Capital.com failed")):
            with self.subTest(error=type(error).__name__):
                broker = Broker()
                broker.routes[("GET", "/api/v1/markets/EURUSD")] = error
                output, _ = self.assert_failed(broker)
                self.assertIn(headline, output)

    def test_rate_limit_and_server_errors_before_submission(self):
        for status, body, text in ((429, {"errorCode": "error.too-many.requests"}, "FAILED: Too many requests."),
                                   (500, {}, "FAILED: Capital.com server error.")):
            with self.subTest(status=status):
                broker = Broker()
                broker.routes[("POST", "/api/v1/session")] = reply(status, body)
                output, _ = self.assert_failed(broker)
                self.assertIn(text, output)

    def test_account_that_is_not_demo_is_refused(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/session")] = reply(
            200, {"hasActiveDemoAccounts": False, "currentAccountId": ACCOUNT}, TOKENS)
        output, _ = self.assert_failed(broker)
        self.assertIn("FAILED: DEMO account verification failed.", output)
        self.assertIn("did not report an active Capital.com DEMO account", output)

    def test_closed_market(self):
        broker = Broker()
        broker.routes[("GET", "/api/v1/markets/EURUSD")] = reply(200, market(status="CLOSED"))
        output, _ = self.assert_failed(broker)
        self.assertEqual(output, "FAILED: EURUSD market is closed.\n"
                         "Reason: Capital.com reports the market status as CLOSED.\n"
                         "Suggestion: Try again when the market opens.\nNo order was submitted.\n")

    def test_size_outside_the_dealing_rules(self):
        broker = Broker()
        broker.routes[("GET", "/api/v1/markets/EURUSD")] = reply(200, market(minimum=1000))
        output, _ = self.assert_failed(broker)
        self.assertIn("FAILED: Invalid trading quantity.", output)
        self.assertIn("from 1000 to 1000000", output)

    def test_eurusd_unavailable(self):
        broker = Broker()
        broker.routes[("GET", "/api/v1/markets/EURUSD")] = reply(404, {"errorCode": "error.not-found.epic"})
        output, _ = self.assert_failed(broker)
        self.assertIn("FAILED: EURUSD is unavailable.", output)

    def test_conflicting_eurusd_position_blocks_the_order(self):
        for direction in ("BUY", "SELL"):
            with self.subTest(direction=direction):
                broker = Broker()
                held = position(deal_id="fixture-existing-0004", direction=direction)
                broker.routes[("GET", "/api/v1/positions")] = reply(200, {"positions": [held]})
                output, broker = self.assert_failed(broker)
                self.assertIn("FAILED: A EURUSD position is already open.", output)
                self.assertTrue(output.endswith("No order was submitted.\n"))
                self.assertEqual(broker.count("GET", "/api/v1/workingorders"), 0)

    def test_conflicting_eurusd_working_order_blocks_the_order(self):
        broker = Broker()
        broker.routes[("GET", "/api/v1/workingorders")] = reply(200, {"workingOrders": [
            {"workingOrderData": {"epic": "EURUSD", "dealId": "fixture-working-0005"}}]})
        output, _ = self.assert_failed(broker)
        self.assertIn("FAILED: A EURUSD working order already exists.", output)

    def test_unverifiable_exposure_blocks_the_order(self):
        for route, value in ((("GET", "/api/v1/positions"), reply(200, {"positions": "unavailable"})),
                             (("GET", "/api/v1/positions"), reply(200, {"positions": [{"unexpected": True}]})),
                             (("GET", "/api/v1/positions"), reply(500, {})),
                             (("GET", "/api/v1/positions"), requests.exceptions.ReadTimeout("fixture")),
                             (("GET", "/api/v1/workingorders"), reply(200, {})),
                             (("GET", "/api/v1/workingorders"), reply(200, {"workingOrders": [{}]}))):
            with self.subTest(route=route, value=value):
                broker = Broker()
                broker.routes[route] = value
                output, broker = self.assert_failed(broker)
                self.assertTrue(output.endswith("No order was submitted.\n"))
                self.assertLessEqual(broker.count(*route), 1)  # Read-only, never retried.

    def test_insufficient_margin(self):
        for route, value in (
                (("POST", "/api/v1/positions"), reply(400, {"errorCode": "error.insufficient.funds"})),
                (("GET", f"/api/v1/confirms/{REFERENCE}"),
                 reply(200, confirmation(dealStatus="REJECTED", reason="INSUFFICIENT_MARGIN", affectedDeals=[])))):
            with self.subTest(route=route):
                broker = Broker()
                broker.routes[route] = value
                output, _ = self.assert_failed(broker, orders=1)
                self.assertIn("FAILED: Insufficient funds or margin.", output)
                self.assertTrue(output.endswith("Capital.com rejected the order; no position was opened.\n"))

    def test_rate_limited_order_is_a_confirmed_rejection(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/positions")] = reply(429, {})
        output, _ = self.assert_failed(broker, orders=1)
        self.assertIn("FAILED: Too many requests.\nReason: Capital.com returned HTTP 429 without a reason code.", output)

    def test_market_closed_rejection_from_the_broker(self):
        broker = Broker()
        broker.routes[("GET", f"/api/v1/confirms/{REFERENCE}")] = reply(
            200, confirmation(dealStatus="REJECTED", reason="MARKET_CLOSED", affectedDeals=[]))
        output, _ = self.assert_failed(broker, orders=1)
        self.assertIn("FAILED: EURUSD market is closed.\nReason: Broker code: MARKET_CLOSED.", output)

    def test_broker_rejection_without_a_known_cause(self):
        for route, value in (
                (("POST", "/api/v1/positions"), reply(400, {"errorCode": "error.fixture.unexplained"})),
                (("POST", "/api/v1/positions"), reply(400, {"errorCode": "<script>" + "x" * 200})),
                (("GET", f"/api/v1/confirms/{REFERENCE}"),
                 reply(200, confirmation(dealStatus="REJECTED", reason="UNKNOWN", affectedDeals=[])))):
            with self.subTest(route=route):
                broker = Broker()
                broker.routes[route] = value
                output, broker = self.assert_failed(broker, orders=1)
                self.assertIn("FAILED: Capital.com rejected the order.", output)
                self.assertIn("The exact cause could not be determined.", output)
                self.assertNotIn("<script>", output)
                self.assertEqual(broker.count("GET", f"/api/v1/positions/{DEAL_ID}"), 0)


class DemoOnlyTests(DemoOrderTestCase):
    def test_trading_and_live_arguments_are_rejected_before_credentials(self):
        for argv in (["--REAL"], ["--real"], ["--REA"], ["--environment", "live"], ["--symbol", "GBPUSD"],
                     ["--size", "1"], ["--account", "x"], ["--max-orders", "2"], ["live"]):
            with self.subTest(argv=argv):
                broker = Broker()
                stderr = io.StringIO()
                with patch.object(requests.sessions.Session, "send", broker.send), \
                     patch("trading_bot.api.client.load_credentials") as loader, \
                     patch.object(TradingApi, "__init__", side_effect=AssertionError("no client")), \
                     redirect_stderr(stderr), self.assertRaises(SystemExit) as stopped:
                    SCRIPT.main(argv)
                self.assertEqual(stopped.exception.code, 1)  # 2 is reserved for UNKNOWN.
                self.assertIn("unrecognized arguments", stderr.getvalue())
                loader.assert_not_called()
                self.assertEqual(broker.requests, [])

    def test_a_misrouted_endpoint_is_refused_before_any_request(self):
        output, broker = self.assert_failed(extra=[
            patch("trading_bot.api.client.endpoint", return_value=LIVE_URL)])
        self.assertIn("FAILED: The DEMO safety guard blocked a request.", output)
        self.assertEqual(broker.requests, [])

    def test_the_transport_guard_blocks_live_even_if_every_other_check_were_bypassed(self):
        output, broker = self.assert_failed(extra=[
            patch("trading_bot.api.client.endpoint", return_value=LIVE_URL), patch.object(SCRIPT, "DEMO_URL", LIVE_URL)])
        self.assertIn("Guard: blocked_non_demo_url.", output)
        self.assertEqual(broker.requests, [])  # The LIVE request never reached the transport.

    def test_a_redirect_is_not_followed(self):
        broker = Broker()
        broker.routes[("POST", "/api/v1/session")] = reply(302, {}, {"Location": LIVE_URL + "/api/v1/session"})
        output, broker = self.assert_failed(broker)
        self.assertEqual(len(broker.requests), 1)

    def test_the_client_is_always_constructed_for_demo(self):
        tree = ast.parse((ROOT / "test.py").read_text())
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and getattr(node.func, "id", None) == "TradingApi"]
        self.assertEqual(len(calls), 1)
        keywords = {k.arg: k.value for k in calls[0].keywords}
        self.assertEqual(calls[0].args, [])
        self.assertEqual(set(keywords), {"environment", "auto_authenticate"})
        self.assertEqual(keywords["environment"].value, "demo")
        source = (ROOT / "test.py").read_text()
        for forbidden in ("LIVE_URL", "real_account", "closePosition", "deleteWorkingOrder", "updatePosition",
                          "switchesActiveAccount", "configure_read_retries"):
            self.assertNotIn(forbidden, source)

    def test_help_exits_without_credentials_authentication_or_orders(self):
        broker = Broker()
        with patch.object(requests.sessions.Session, "send", broker.send), \
             patch("trading_bot.api.client.load_credentials", side_effect=AssertionError("credentials")) as loader, \
             patch.object(TradingApi, "__init__", side_effect=AssertionError("authentication")), \
             patch("sys.argv", ["test.py", "--help"]), redirect_stdout(io.StringIO()) as output, \
             self.assertRaises(SystemExit) as stopped:
            runpy.run_path(str(ROOT / "test.py"), run_name="__main__")
        self.assertEqual(stopped.exception.code, 0)
        text = output.getvalue()
        self.assertIn("usage: test.py [-h]", text)
        for phrase in ("uv run test.py", "DEMO", "EURUSD", "BUY", "size 100", "UNKNOWN", "not an offline unit test"):
            self.assertIn(phrase, text)
        self.assertNotIn("--REAL", text)
        loader.assert_not_called()
        self.assertEqual(broker.requests, [])

    def test_import_is_safe(self):
        with patch.object(TradingApi, "__init__", side_effect=AssertionError("constructed")), \
             patch.object(requests.sessions.Session, "send", side_effect=AssertionError("network")), \
             redirect_stdout(io.StringIO()) as output:
            spec = importlib.util.spec_from_file_location("demo_order_test_import", ROOT / "test.py")
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
        self.assertEqual(output.getvalue(), "")
        self.assertEqual((SCRIPT.SYMBOL, SCRIPT.DIRECTION, SCRIPT.SIZE), ("EURUSD", "BUY", 100))


class AutomaticDiagnosisTests(DemoOrderTestCase):
    def test_a_failing_diagnosis_keeps_the_original_outcome(self):
        for route, value, code, first in (
                (("GET", "/api/v1/markets/EURUSD"), reply(200, market(status="CLOSED")), 1,
                 "FAILED: The test stopped at the market step. Automatic diagnosis failed.\n"),
                (("POST", "/api/v1/positions"), requests.exceptions.ConnectionError("fixture"), 2,
                 "UNKNOWN: Order execution could not be confirmed.\nReason: Automatic diagnosis failed.\n"),
                (("POST", "/api/v1/positions"), reply(400, {"errorCode": "error.insufficient.funds"}), 1,
                 "FAILED: The test stopped at the submission step. Automatic diagnosis failed.\n")):
            with self.subTest(route=route):
                broker = Broker()
                broker.routes[route] = value
                failing = patch.object(SCRIPT, "diagnose", side_effect=RuntimeError("diagnosis bug"))
                result, output, broker = self.run_script(broker, extra=[failing])
                self.assertEqual(result, code)
                self.assertTrue(output.startswith(first), output)
                self.assertNotIn("diagnosis bug", output)
                self.assertLessEqual(len(broker.orders), 1)

    def test_diagnosis_receives_the_failure_context(self):
        broker = Broker()
        broker.routes[("GET", f"/api/v1/confirms/{REFERENCE}")] = reply(200, confirmation(dealStatus="PENDING"))
        self.run_script(broker)
        context, error = self.diagnose.call_args.args
        self.assertEqual(context["stage"], "confirmation")
        self.assertEqual(context["deal_reference"], REFERENCE)
        self.assertIs(context["order_sent"], True)
        self.assertNotIn("deal_id", context)
        self.assertIsInstance(error, IntegrationError)

    def test_diagnose_never_makes_a_request(self):
        contexts = [({"stage": "authentication", "http_status": 401, "auth_error": "invalid_api_key"},
                     IntegrationError("http_request_failed")),
                    ({"stage": "submission", "rejected": True, "broker_code": "error.fixture"},
                     IntegrationError("http_request_failed")),
                    ({"stage": "confirmation", "order_sent": True}, TradingUnavailable("connection_failed", mutation=True)),
                    ({"stage": "position"}, KeyError("position")),
                    ({"stage": "configuration"}, ConfigurationError("shared_credentials_file_missing"))]
        with patch.object(requests.sessions.Session, "send", side_effect=AssertionError("network")) as send, \
             patch.object(TradingApi, "__init__", side_effect=AssertionError("client")):
            for context, error in contexts:
                self.assertIsInstance(diagnose(context, error), Diagnosis)
        send.assert_not_called()
        source = Path(order_diagnostics.__file__).read_text()
        for forbidden in ("import requests", "TradingApi", "_request(", "createPosition", "closePosition"):
            self.assertNotIn(forbidden, source)


class DiagnoseTests(unittest.TestCase):
    def headline(self, context, error):
        return diagnose(context, error).headline

    def test_authentication_codes_map_only_to_their_own_cause(self):
        for category, reason in (("invalid_api_key", "Invalid API key."),
                                 ("expired_api_key", "The API key has expired."),
                                 ("disabled_api_key", "The API key is disabled."),
                                 ("missing_api_key", "Capital.com received no API key.")):
            result = diagnose({"stage": "authentication", "http_status": 401, "auth_error": category},
                              IntegrationError("http_request_failed"))
            self.assertEqual((result.headline, result.reason), ("Authentication rejected.", reason))
        forbidden = diagnose({"stage": "authentication", "http_status": 403, "auth_error": "unknown_error_code"},
                             IntegrationError("http_request_failed"))
        self.assertIn("HTTP 403", forbidden.reason)
        self.assertIn("could not be determined", forbidden.reason)

    def test_every_network_category_has_an_explanation(self):
        for reason in ("dns_resolution_failed", "connection_timeout", "read_timeout", "network_timeout",
                       "tls_connection_failed", "connection_failed", "proxy_connection_failed",
                       "network_request_failed"):
            self.assertIn(reason, order_diagnostics.NETWORK)
            self.assertEqual(self.headline({"stage": "account"}, TradingUnavailable(reason)),
                             order_diagnostics.NETWORK[reason][0])

    def test_permission_and_session_errors_after_login(self):
        self.assertEqual(self.headline({"stage": "exposure", "http_status": 403}, IntegrationError("http_request_failed")),
                         "API access denied.")
        self.assertEqual(self.headline({"stage": "market", "http_status": 401}, IntegrationError("http_request_failed")),
                         "The session was rejected.")

    def test_account_verification_codes(self):
        for code in ("authenticated_environment_not_verified", "active_account_environment_mismatch",
                     "account_discovery_failed"):
            self.assertEqual(self.headline({"stage": "account"}, RuntimeError(code)), "DEMO account verification failed.")

    def test_unknown_errors_never_echo_their_text(self):
        result = diagnose({"stage": "position"}, ValueError("token=fixture-SECRET https://example.invalid"))
        self.assertEqual(result.headline, "The resulting position could not be verified.")
        self.assertNotIn("SECRET", result.reason)
        self.assertIn("could not be determined", result.reason)

    def test_confirmation_summary_keeps_only_code_tokens(self):
        self.assertEqual(order_diagnostics.confirmation_summary(
            {"dealStatus": "REJECTED", "reason": "free text with spaces", "status": "OPEN", "level": 1.1}),
            {"dealStatus": "REJECTED", "status": "OPEN"})

    def test_error_code_is_a_bounded_token(self):
        self.assertEqual(order_diagnostics.error_code(reply(400, {"errorCode": "error.invalid.size: 0.5"})),
                         "error.invalid.size")
        for body in ({"errorCode": "has spaces"}, {"errorCode": "x" * 81}, {"errorCode": 4}, ["x"], None):
            self.assertIsNone(order_diagnostics.error_code(reply(400, body)))

    def test_rejection_names_a_cause_only_from_the_code(self):
        self.assertIsNone(order_diagnostics.rejection("error.fixture.unexplained"))
        self.assertIsNone(order_diagnostics.rejection(None))
        self.assertEqual(order_diagnostics.rejection("error.invalid.size.minvalue").headline, "Invalid trading quantity.")
        self.assertEqual(order_diagnostics.rejection("error.not-found.epic").headline, "EURUSD is unavailable.")


if __name__ == "__main__":
    unittest.main()
