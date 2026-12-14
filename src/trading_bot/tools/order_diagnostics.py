"""Explain why test.py's DEMO order test stopped, using evidence the test already collected.

``diagnose`` makes no request of any kind, so it can never send, change or close an
order or position, or contact LIVE. It only explains; test.py decides the outcome
(FAILED or UNKNOWN) from its own evidence, and keeps it if this module fails.

Every cause it names comes from evidence: a broker error code, an HTTP status, a
network error category, a confirmation field or a pre-submission check. When the
evidence does not establish a cause, the explanation says so.
"""

from typing import NamedTuple
import re

from trading_bot.api.network_errors import TradingUnavailable
from trading_bot.config.trading_config import ConfigurationError


class Diagnosis(NamedTuple):
    headline: str
    reason: str | None = None
    suggestion: str | None = None


_CODE = re.compile(r"[A-Za-z0-9_.\-]{1,80}")
UNDETERMINED = "The exact cause could not be determined."


def error_code(response):
    """The broker's error code token, or None. Never any other response text."""
    try:
        value = response.json()
    except (ValueError, TypeError):
        return None
    code = value.get("errorCode") if isinstance(value, dict) else None
    code = code.split(":", 1)[0].strip() if isinstance(code, str) else None
    return code if code and _CODE.fullmatch(code) else None


def capture_error_codes(transport):
    """Keep the error code of the latest broker response on ``transport.last_error_code``.

    DemoTransport records only authentication error categories; order rejections need
    the code itself. The response is not altered and nothing else is kept.
    """
    send = transport.original_send
    transport.last_error_code = None

    def observed(session, request, **kwargs):
        response = send(session, request, **kwargs)
        transport.last_error_code = error_code(response) if response.status_code != 200 else None
        return response

    transport.original_send = observed


def confirmation_summary(confirmation):
    """Only the status fields of a confirmation, and only if they are code-like tokens."""
    if not isinstance(confirmation, dict):
        return {}
    return {key: value for key in ("dealStatus", "status", "reason")
            if isinstance(value := confirmation.get(key), str) and _CODE.fullmatch(value)}


CONFIGURATION = {
    "shared_credentials_file_missing": Diagnosis(
        "Configuration file .env was not found.",
        "test.py reads credentials only from the .env file in the project folder.",
        "Copy .env.example to .env, fill in X-CAP-API-KEY, identifier and password, then run: chmod 600 .env"),
    "shared_credentials_require_private_regular_file_mode_600": Diagnosis(
        "The .env file is not private.",
        ".env must be a regular file (not a link) readable only by you.",
        "Run: chmod 600 .env"),
    "invalid_or_placeholder_shared_credentials": Diagnosis(
        "Credentials are missing or incomplete.",
        "X-CAP-API-KEY, identifier and password must all be set in .env, without placeholders or extra spaces.",
        "Fill in all three values in .env."),
    "shared_credentials_parse_error": Diagnosis(
        "The .env file could not be read.", "It contains a line that is not a valid KEY=value setting.",
        "Fix the .env syntax (compare it with .env.example)."),
    "duplicate_shared_configuration_variable": Diagnosis(
        "The .env file sets a value twice.", None, "Keep one line each for X-CAP-API-KEY, identifier and password."),
    "unexpected_shared_configuration_variable": Diagnosis(
        "The .env file contains an unsupported setting.", "Only X-CAP-API-KEY, identifier and password are used.",
        "Remove the other settings from .env."),
    "ambiguous_unquoted_credential_comment": Diagnosis(
        "A credential in .env is followed by an unquoted comment.", None,
        "Put the value in quotes, or move the comment to its own line."),
}

AUTHENTICATION = {
    "invalid_api_key": ("Invalid API key.", "Check X-CAP-API-KEY in .env."),
    "missing_api_key": ("Capital.com received no API key.", "Set X-CAP-API-KEY in .env."),
    "expired_api_key": ("The API key has expired.", "Create a new API key in Capital.com and update .env."),
    "disabled_api_key": ("The API key is disabled.", "Enable the API key in Capital.com, or create a new one."),
    "invalid_login_details": (
        "Capital.com rejected the login identifier or password.",
        "Check identifier (your Capital.com login) and password (the API key's custom password) in .env."),
}

NETWORK = {
    "dns_resolution_failed": ("The Capital.com DEMO address could not be resolved (DNS).",
                              "Check your internet connection, DNS, VPN or WSL network settings."),
    "connection_timeout": ("The connection to Capital.com timed out.",
                           "Check your internet connection, firewall or VPN, then try again."),
    "read_timeout": ("Capital.com did not respond in time.", "Try again later."),
    "network_timeout": ("The network request timed out.", "Check your internet connection, then try again."),
    "tls_connection_failed": ("The secure (TLS) connection to Capital.com failed.",
                              "Check the system clock, and any proxy or antivirus that inspects HTTPS traffic."),
    "connection_failed": ("The connection to Capital.com failed.",
                          "Check your internet connection, firewall or VPN, then try again."),
    "proxy_connection_failed": ("The configured proxy could not be reached.", "Check your proxy settings."),
    "network_request_failed": ("The network request failed.", "Check your internet connection, then try again."),
}

ACCOUNT = {
    "authenticated_environment_not_verified": Diagnosis(
        "DEMO account verification failed.", "The login did not report an active Capital.com DEMO account.",
        "Use API credentials that belong to a Capital.com DEMO account."),
    "active_account_environment_mismatch": Diagnosis(
        "DEMO account verification failed.", "The active account is not an enabled DEMO CFD account.",
        "Select an enabled DEMO CFD account in Capital.com; test.py never switches accounts."),
    "login_session_account_mismatch_no_switch_performed": Diagnosis(
        "DEMO account verification failed.", "The active account changed during login.", "Run the test again."),
    "active_account_changed": Diagnosis(
        "The active account changed during the test.", "test.py never switches accounts.",
        "Make sure nothing else is switching accounts, then run again."),
}

# Fixed test steps, used when the evidence does not name a more specific cause.
STAGES = {
    "configuration": "Configuration could not be loaded.",
    "authentication": "Authentication failed.",
    "account": "DEMO account verification failed.",
    "market": "EURUSD market details could not be verified.",
    "exposure": "Existing EURUSD exposure could not be verified.",
    "submission": "The order submission failed.",
    "confirmation": "The order confirmation could not be verified.",
    "position": "The resulting position could not be verified.",
}

# DemoTransport refuses these before anything is sent.
SAFETY_GUARD = {"blocked_non_demo_url", "demo_endpoint_required", "request_budget_exceeded",
                "unlisted_read_blocked", "order_submission_blocked", "unexpected_order_payload",
                "position_close_blocked", "unlisted_mutation_blocked", "authentication_retry_blocked"}

KNOWN_STOPS = {
    "invalid_api_response": "Capital.com returned a response that could not be read.",
    "invalid_deal_identifier": "Capital.com acknowledged the order without a usable deal reference.",
    "confirmation_unresolved_no_mutation_retry": (
        "The order confirmation did not arrive in time: it was still pending or unavailable after 5 checks."),
    "confirmation_reference_mismatch": "The confirmation did not match the submitted order's reference.",
    "confirmation_not_accepted": "The confirmation reported neither ACCEPTED nor REJECTED.",
    "confirmation_mismatch": "The confirmation does not match BUY 100 EURUSD.",
    "position_ownership_unproven": "The confirmation does not identify one newly opened position.",
    "position_not_found": "The opened position could not be read.",
    "owned_position_changed_or_mismatched": "The position does not match the order (EURUSD, BUY, size 100).",
}


def rejection(code):
    """Name a rejection cause only when the broker's own code says it."""
    text = (code or "").lower()
    if "too-many" in text or re.search(r"rate[._-]?limit", text):
        return Diagnosis("Too many requests.", None, "Wait a minute, then try again.")
    if any(word in text for word in ("closed", "offline", "suspend")):
        return Diagnosis("EURUSD market is closed.", None, "Try again when the market opens.")
    if any(word in text for word in ("fund", "margin", "balance")):
        return Diagnosis("Insufficient funds or margin.", None, "Add funds to your DEMO account, then try again.")
    if any(word in text for word in ("size", "amount", "quantity")):
        return Diagnosis("Invalid trading quantity.", "Capital.com did not accept size 100 for EURUSD.")
    if any(word in text for word in ("epic", "instrument")):
        return Diagnosis("EURUSD is unavailable.", "Capital.com did not accept the EURUSD instrument.")
    return None


def _rejected(context):
    code = context.get("broker_code") or confirmation_summary(context.get("confirmation")).get("reason")
    status = context.get("http_status")
    evidence = (f"Broker code: {code}." if code
                else f"Capital.com returned HTTP {status} without a reason code." if status
                else "Capital.com gave no reason code.")
    named = rejection(code) or (rejection("too-many") if status == 429 else None)
    if named is not None:
        return named._replace(reason=" ".join(filter(None, (named.reason, evidence))))
    return Diagnosis("Capital.com rejected the order.", f"{evidence} {UNDETERMINED}",
                     "Check your Capital.com DEMO account, or try again later.")


def _http(context, status):
    stage, auth = context.get("stage"), context.get("auth_error")
    if status == 429 or auth == "rate_limited":
        return Diagnosis("Too many requests.", "Capital.com returned HTTP 429.", "Wait a minute, then try again.")
    if status >= 500:
        return Diagnosis("Capital.com server error.", f"Capital.com returned HTTP {status}.", "Try again later.")
    if stage == "authentication":
        if auth in AUTHENTICATION:
            reason, suggestion = AUTHENTICATION[auth]
            return Diagnosis("Authentication rejected.", reason, suggestion)
        if status == 403:
            return Diagnosis("Authentication rejected.", "Capital.com returned HTTP 403 (access denied). " + UNDETERMINED,
                             "Check that the API key is enabled and allowed to use this account.")
        return Diagnosis("Authentication rejected.",
                         f"Capital.com returned HTTP {status} without a recognized reason. " + UNDETERMINED,
                         "Check X-CAP-API-KEY, identifier and password in .env.")
    if status == 401:
        return Diagnosis("The session was rejected.", "Capital.com returned HTTP 401 after login.", "Run the test again.")
    if status == 403:
        return Diagnosis("API access denied.", "Capital.com returned HTTP 403: the API key may lack permission for this.",
                         "Check the API key's permissions in Capital.com.")
    if stage == "market" and status == 404:
        return Diagnosis("EURUSD is unavailable.", "Capital.com did not find the EURUSD market for this account.")
    return Diagnosis(STAGES.get(stage, "The test stopped."), f"Capital.com returned HTTP {status}. " + UNDETERMINED)


def _market(context, code):
    market = context.get("market") or {}
    status = market.get("market_status")
    if code == "market_closed":
        if status != "TRADEABLE":
            return Diagnosis("EURUSD market is closed.", f"Capital.com reports the market status as {status}.",
                             "Try again when the market opens.")
        return Diagnosis("EURUSD does not accept new market orders right now.",
                         f"Market modes: {', '.join(market.get('market_modes') or ['none'])}; "
                         f"market orders: {market.get('market_order_preference')}.", "Try again later.")
    if code == "order_size_not_allowed":
        return Diagnosis("Invalid trading quantity.",
                         f"Capital.com allows EURUSD sizes from {market.get('minimum_size')} to "
                         f"{market.get('maximum_size')} in steps of {market.get('size_increment')}; this test uses 100.",
                         "This test's size is fixed at 100, so it cannot run on this account.")
    return None


def diagnose(context, error):
    """Return a Diagnosis for the failed ``context`` (see test.py). Makes no requests."""
    stage = context.get("stage")
    code = error.reason if isinstance(error, TradingUnavailable) else str(error) if isinstance(error, Exception) else ""
    if isinstance(error, KeyboardInterrupt):
        return Diagnosis("The test was interrupted.")
    if isinstance(error, ConfigurationError):
        return CONFIGURATION.get(code, Diagnosis(STAGES["configuration"], UNDETERMINED, "Compare .env with .env.example."))
    if code in SAFETY_GUARD:
        return Diagnosis("The DEMO safety guard blocked a request.",
                         f"Guard: {code}. The blocked request was not sent; test.py only contacts Capital.com DEMO.",
                         "Report this problem instead of changing test.py.")
    if context.get("rejected"):
        return _rejected(context)
    if code in NETWORK:
        headline, suggestion = NETWORK[code]
        return Diagnosis(headline, None, suggestion)
    status = context.get("http_status")
    if isinstance(status, int) and status >= 300:
        return _http(context, status)
    if code in ("authentication_failed", "missing_session_tokens", "authentication_unavailable"):
        return Diagnosis("Authentication failed.", "Capital.com did not return a usable session. " + UNDETERMINED,
                         "Check X-CAP-API-KEY, identifier and password in .env.")
    if code in ACCOUNT:
        return ACCOUNT[code]
    if stage == "market" and (market := _market(context, code)) is not None:
        return market
    if code == "eurusd_position_exists":
        return Diagnosis("A EURUSD position is already open.",
                         "A BUY could close, reduce or merge with it, so no order was sent.",
                         "Review or close the EURUSD position in your DEMO account, then run again.")
    if code == "eurusd_working_order_exists":
        return Diagnosis("A EURUSD working order already exists.", "It could interact with the test order, so no order was sent.",
                         "Review or cancel the EURUSD working order in your DEMO account, then run again.")
    if code in KNOWN_STOPS:
        return Diagnosis(KNOWN_STOPS[code])
    if stage == "account":
        return Diagnosis(STAGES["account"], "The account details could not be verified. " + UNDETERMINED)
    # Only this program's own fixed codes are shown; other exception text never is.
    shown = f" ({code})" if re.fullmatch(r"[a-z0-9_]{1,80}", code or "") else ""
    return Diagnosis(STAGES.get(stage, "The test stopped."), f"Unexpected {type(error).__name__}{shown}. {UNDETERMINED}")
