"""Read an account balance and observe credit refusals without changing requests."""

import json
import math
import re
import sys
import threading
import zlib

from keyring.errors import KeyringError

from .auth import WEB_ORIGINS, RunnerError, request_json

LEGACY_SHORTFALL = re.compile(
    r"^(?:Frevana[:\s]+)?(?:insufficient credits?\b|not enough credits?\b|"
    r"out of credits\b|credits (?:are )?exhausted\b)",
    re.IGNORECASE,
)
FAILED = {"failed", "error", "blocked", "insufficient_credits"}


def billing_links(environment):
    base = WEB_ORIGINS[environment]
    return {
        "top_up_url": base
        + "/pricing?mode=change-plan&purchaseCredits=1&source=agent-app-runner",
        "upgrade_url": base + "/upgrade?mode=change-plan&source=agent-app-runner",
    }


def get_credits(credentials):
    result = {
        "balance_status": "unknown",
        "available_credits": None,
        **billing_links(credentials.environment),
    }
    try:
        session = credentials.token()
        subscription = request_json(
            credentials.business_api + "/subscriptions/user",
            bearer=session["access_token"],
        )
        # Do not return an old account's balance if authorization changed mid-query.
        credentials.token(expected_grant=session["grant_id"])
        credits = (
            subscription.get("credits") if isinstance(subscription, dict) else None
        )
        balance = (
            credits.get("total_available_credits")
            if isinstance(credits, dict)
            else None
        )
        if type(balance) in (int, float) and math.isfinite(balance) and balance >= 0:
            result.update(balance_status="known", available_credits=balance)
        else:
            result["error"] = "Frevana did not return a valid credit balance."
    except KeyringError:
        result["error"] = "Open your system credential store and try again."
    except (RunnerError, OSError, ValueError, OverflowError) as error:
        result["error"] = str(error)
    return result


def credit_notice(environment):
    """One stderr event per exec, including concurrent failures from its scripts."""
    lock = threading.Lock()
    sent = False

    def notify():
        nonlocal sent
        with lock:
            if sent:
                return
            sent = True
            event = {
                "event": "frevana_credit_required",
                "code": "insufficient_credits",
                **billing_links(environment),
            }
            try:
                # Scripts may leave a progress message without a trailing newline.
                sys.stderr.write("\n" + json.dumps(event) + "\n")
                sys.stderr.flush()
            except OSError:
                pass  # An unavailable diagnostics stream must not break the relay.

    return notify


def is_credit_error(value, error_context=False, depth=0):
    """Inspect error envelopes, never generated text, prompts or arbitrary JSON."""
    if depth > 5:
        return False
    if isinstance(value, str):
        return error_context and bool(LEGACY_SHORTFALL.match(value.strip()))
    if not isinstance(value, dict):
        return False
    failed = (
        error_context
        or any(
            isinstance(value.get(field), str) and value[field].lower() in FAILED
            for field in ("status", "billing_status", "delivery_status")
        )
        or value.get("type") in ("error", "response.failed", "response.error")
    )
    codes = [value.get(field) for field in ("code", "error_code", "last_error_code")]
    codes = [code.lower() for code in codes if isinstance(code, str) and code]
    if (failed or value.get("error_code")) and "insufficient_credits" in codes:
        return True
    legacy_allowed = not codes and value.get("type") != "insufficient_quota"
    nested = value.get("error")
    if (isinstance(nested, dict) or legacy_allowed) and is_credit_error(
        nested, True, depth + 1
    ):
        return True
    # A different machine code (e.g. provider quota or rate limit) is not a top-up hint.
    if (
        failed
        and legacy_allowed
        and any(
            is_credit_error(value.get(field), True, depth + 1)
            for field in ("message", "error_message", "last_error")
        )
    ):
        return True
    return any(
        is_credit_error(value.get(field), failed, depth + 1)
        for field in ("data", "task", "response")
    )


class CreditErrorObserver:
    """Bounded JSON/SSE inspection alongside byte-for-byte response forwarding."""

    LIMIT = 64 * 1024

    def __init__(self, status, content_type, notify, encoding=""):
        media = content_type.lower().split(";", 1)[0].strip()
        self.error = status >= 400
        self.sse = media == "text/event-stream"
        self.enabled = (
            self.sse
            or media == "application/json"
            or media.endswith("+json")
            or (self.error and media in ("", "text/plain"))
        )
        self.notify = notify
        self.buffer = b""
        self.dropping = False
        self.trailing_cr = False
        encoding = encoding.lower().strip()
        self.decoder = None
        if encoding in ("gzip", "deflate"):
            self.decoder = zlib.decompressobj(31 if encoding == "gzip" else 15)
        elif encoding not in ("", "identity"):
            self.enabled = False

    def inspect(self, data, error_context):
        try:
            value = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            value = data.decode("utf-8", errors="replace")
        if is_credit_error(value, error_context):
            self.notify()

    def event(self, frame):
        if len(frame) > self.LIMIT:
            return
        data = []
        event = b""
        for line in frame.split(b"\n"):
            field, _, value = line.partition(b":")
            value = value.removeprefix(b" ")
            if field == b"data":
                data.append(value)
            elif field == b"event":
                event = value
        self.inspect(
            b"\n".join(data),
            self.error or event in (b"error", b"response.failed", b"response.error"),
        )

    def observe(self, data):
        if not data:
            return
        if not self.sse:
            if len(self.buffer) + len(data) > self.LIMIT:
                self.buffer = b""
                self.enabled = False
            else:
                self.buffer += data
            return
        # Normalize CRLF even when the two bytes arrive in different network chunks.
        if self.trailing_cr and data.startswith(b"\n"):
            data = data[1:]
        self.trailing_cr = data.endswith(b"\r")
        self.buffer += data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        while b"\n\n" in self.buffer:
            frame, self.buffer = self.buffer.split(b"\n\n", 1)
            if not self.dropping:
                self.event(frame)
            self.dropping = False
        if len(self.buffer) > self.LIMIT:
            self.buffer = b"\n" if self.buffer.endswith(b"\n") else b""
            self.dropping = True

    def feed(self, data):
        if not self.enabled:
            return
        if self.decoder is None:
            self.observe(data)
            return
        try:
            while data and self.enabled:
                decoded = self.decoder.decompress(data, self.LIMIT)
                self.observe(decoded)
                data = self.decoder.unconsumed_tail
        except zlib.error:
            self.enabled = False
            self.buffer = b""

    def finish(self):
        if self.enabled and not self.dropping:
            if self.sse:
                self.event(self.buffer)
            else:
                self.inspect(self.buffer, self.error)
        self.buffer = b""
