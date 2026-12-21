"""Errors raised by the SDK. The tree is the same in every SDK language:

    IntelligenceCloudError
    |- ApiError (status, code, server_message, request_id, public_message; .message = server_message)
    |   |- AuthError (an API key that cannot be used: code API_KEY_INVALID)
    |   |   |- MfaRequiredError
    |   |   `- PasswordExpiredError
    |   |- ApiKeyNotAllowedError (operation)
    |   |- NotFoundError, ConflictError, ValidationError, RateLimitError (retry_after)
    |   `- NetworkError (status 0; kind transport | timeout | decoding)
    |- InvalidRequestError (also a ValueError)
    |- WrongLoginError
    |   `- FrontlineRequiredError (kept for client.intelligence)
    |- ConnectorError
    |   `- ConnectorTimeoutError
    |- ExtensionMappingError
    |- AccountError (step, result, cause, find())
    |- WebhookPayloadError (also a ValueError)
    |   `- PayloadTooLargeError
    `- WebhookSignatureError (reason)
"""
from __future__ import annotations

import re
from typing import Any, List, Optional, TypeVar

E = TypeVar("E", bound=BaseException)

EXTENSION_CONFLICT_MESSAGE = "Extension is already monitored at another location."
MFA_MESSAGE = ("Integration users signing in with a password need MFA off for their company. "
               "Use an API key instead: see https://docs.intelligence.cloud/sdk/moving-from-0-3")


class IntelligenceCloudError(Exception):
    """Base class for every SDK error."""


class InvalidRequestError(IntelligenceCloudError, ValueError):
    """The request was refused by the SDK before it was sent (unknown filter, bad date, too many ids...)."""


class ApiError(IntelligenceCloudError):
    """The API answered with an error status.

    ``str(error)`` carries only the status, code and request id, plus text the SDK wrote itself
    (``public_message``). The server's own text is on ``server_message`` (also ``message``): it can echo
    phone numbers or other values from the request, so keep it out of logs. Log ``status``, ``code`` and
    ``request_id``.
    """

    def __init__(self, status: int, code: Optional[str], message: str, request_id: Optional[str] = None,
                 *, public_message: Optional[str] = None):
        from ._apikey import redact_keys
        self.status = status
        self.code = code
        self.server_message = redact_keys(message)  # an API key never appears in an error
        self.request_id = request_id
        self.public_message = redact_keys(public_message)
        super().__init__(self._text())

    @property
    def message(self) -> str:
        """The server's own text; the same as ``server_message``."""
        return self.server_message

    @message.setter
    def message(self, value: str) -> None:
        from ._apikey import redact_keys
        self.server_message = redact_keys(value)

    def _text(self) -> str:
        parts = [f"HTTP {self.status}"]
        if self.code:
            parts.append(str(self.code))
        text = " ".join(parts)
        if self.public_message:
            text += f": {self.public_message}"
        if self.request_id:
            text += f" (request_id {self.request_id})"
        return text


class NetworkError(ApiError):
    """The request did not complete: no connection, a timeout, or a response that could not be read.

    ``status`` is 0 and ``code`` is ``network_error`` or ``timeout``. ``kind`` is ``transport``, ``timeout``
    or ``decoding``. The underlying HTTP library error is deliberately not attached: it holds the request,
    and a request can hold a password, a token or a connection key."""

    def __init__(self, kind: str, detail: str, request_sent: bool = True):
        self.kind = kind
        # False when the connection was never made (the server cannot have acted on the request).
        self.request_sent = request_sent
        super().__init__(0, "timeout" if kind == "timeout" else "network_error", "The request did not complete.",
                         public_message=f"the request did not complete ({detail})")


class AuthError(ApiError):
    """401: sign-in failed, the token could not be renewed, or the API key cannot be used (``code``
    ``API_KEY_INVALID``: not valid, expired, revoked, or its user deactivated; the platform does not say
    which). With an API key a 401 is final: the client never retries it."""


class ApiKeyNotAllowedError(ApiError):
    """403 ``API_KEY_NOT_ALLOWED``: no API key may make this request (sign-in, the MFA settings,
    and a few catalogue reads). ``operation`` names it as ``"<METHOD> <path template>"``. The client raises
    it before sending only for requests no key will ever make (sign-in, MFA settings, a person's own
    webhooks on ``/me/webhooks``); otherwise it comes
    from the platform's answer."""

    def __init__(self, operation: str, *, request_id: Optional[str] = None, message: Optional[str] = None,
                 server_message: str = "API keys cannot be used for this request."):
        self.operation = operation
        super().__init__(403, "API_KEY_NOT_ALLOWED", server_message, request_id,
                         public_message=message or f"{operation} is not available with an API key.")


class PasswordExpiredError(AuthError):
    """The integration user's password has expired. A person sets a new one in the app; then update
    your secret store and sign in again."""


class MfaRequiredError(AuthError):
    """Sign-in returned ``mfa_required``. Integration users need MFA off for their company.
    ``status`` is the sign-in response's status (200) and ``code`` is ``mfa_required``."""

    def __init__(self, message: str = MFA_MESSAGE, status: int = 200):
        super().__init__(status, "mfa_required", message, public_message=message)

    def _text(self) -> str:
        return self.public_message or MFA_MESSAGE


class NotFoundError(ApiError):
    """404. Also returned for records outside your login's scope."""

    def _text(self) -> str:
        return super()._text() + " Not found, or outside what this login can see."


class ConflictError(ApiError):
    """409: duplicate name or email, already active or inactive, or an extension already monitored.

    ``location`` is the reply's ``Location`` header when it has one: a repeated signing-secret create
    (``SECRET_ALREADY_CREATED``) names the secret the first request made there."""

    def __init__(self, status: int, code: Optional[str], message: str, request_id: Optional[str] = None,
                 extensions: Optional[List[str]] = None, *, public_message: Optional[str] = None,
                 location: Optional[str] = None):
        self.extensions: List[str] = extensions or []
        self.location: Optional[str] = location
        super().__init__(status, code, message, request_id, public_message=public_message)


class ValidationError(ApiError):
    """400 or 422: the request was malformed or a value was refused."""


class RateLimitError(ApiError):
    """429 after the SDK's retries ran out."""

    def __init__(self, status: int, code: Optional[str], message: str, request_id: Optional[str] = None,
                 retry_after: Optional[float] = None, *, public_message: Optional[str] = None):
        self.retry_after = retry_after
        super().__init__(status, code, message, request_id, public_message=public_message)


class ConnectorError(IntelligenceCloudError):
    """A connector ended in ``error``. ``state_reason`` says why (for example ``invalid_permissions``)."""

    def __init__(self, connector: Any):
        data = connector if isinstance(connector, dict) else {}
        self.connector = data
        self.connector_id = data.get("id")
        self.status = data.get("status")
        self.state_reason = data.get("state_reason")
        self.status_message = data.get("status_message")
        super().__init__(f"Connector {self.connector_id} is in error: {self.state_reason or 'unknown reason'}")


class ConnectorTimeoutError(ConnectorError):
    """The connector did not reach a final status in time. Check it again later with get_connector.
    ``state_reason`` is usually empty: the connector is still settling."""

    def __init__(self, connector: Any, waited: float):
        data = connector if isinstance(connector, dict) else {}
        self.connector = data
        self.connector_id = data.get("id")
        self.status = data.get("status")
        self.state_reason = data.get("state_reason")
        self.status_message = data.get("status_message")
        self.waited = waited
        IntelligenceCloudError.__init__(self, f"Connector {self.connector_id} still {self.status!r} after {waited:.0f} s")


class ExtensionMappingError(IntelligenceCloudError):
    """A helper created or updated the user, but could not map the user's numbers.

    The usual cause is a connector that is not ``active`` yet. Fix the connector, then run the helper
    again (it finds the user and carries on) or call ``accounts.sync_lines``.
    """

    def __init__(self, user_id: Optional[str], cause: ApiError):
        self.user_id = user_id
        self.cause = cause
        super().__init__(f"User {user_id}: numbers not mapped ({cause}). Number mappings need an active "
                         "connector and extensions no other location monitors.")


class AccountError(IntelligenceCloudError):
    """An account helper stopped part-way.

    ``step`` names the step it reached, ``result`` is the result so far (the same type the helper
    returns) and ``cause`` is the error that stopped it. Run the helper again with the same input: it
    finds what exists and carries on.
    """

    def __init__(self, step: str, result: Any, cause: BaseException):
        self.step = step
        self.result = result
        self.cause = cause
        super().__init__(f"Stopped at step {step!r}: {cause}. Run the helper again to continue.")

    def find(self, error_type: "type[E]") -> "Optional[E]":
        """The first error of ``error_type`` in the cause chain (``cause``, its ``cause`` ...), or None.

        A line another location holds arrives as AccountError -> ExtensionMappingError -> ConflictError:
        ``err.find(ConflictError)`` returns the ConflictError."""
        seen = set()
        err: Optional[BaseException] = self.cause
        while err is not None and id(err) not in seen:
            seen.add(id(err))
            if isinstance(err, error_type):
                return err
            nxt = getattr(err, "cause", None)
            err = nxt if isinstance(nxt, BaseException) else err.__cause__
        return None


class WrongLoginError(IntelligenceCloudError):
    """The helper needs the other kind of login.

    Account helpers (``client.accounts``) need an administrator login. Conversation helpers
    (``client.conversations``) need the person's own user login: their own API key, or their sign-in.
    """

    def __init__(self, role: Optional[str], needed: str):
        self.role = role
        self.needed = needed
        if needed == "admin":
            text = (f"This login has role {role!r}. Account helpers need an administrator login: "
                    "create the client with an administrator's API key.")
        else:
            text = (f"This login has role {role!r}. Conversation helpers need a user login: a frontline "
                    "user's own API key (the person whose calls, tasks and alerts you want), or their sign-in.")
        super().__init__(text)


class FrontlineRequiredError(WrongLoginError):
    """``client.intelligence`` conversation data needs a frontline login: the frontline user's own API key,
    or their sign-in. Admin logins and admin keys see empty lists by design. A WrongLoginError, kept under
    this name for ``client.intelligence``."""

    def __init__(self, role: Optional[str]):
        self.role = role
        self.needed = "user"
        IntelligenceCloudError.__init__(
            self, f"This login has role {role!r}. Conversation data (calls, alerts, tasks, insights) needs a "
            "frontline_user login, such as a frontline user's own API key; admin logins get empty lists.")


class WebhookPayloadError(IntelligenceCloudError, ValueError):
    """The webhook body is not JSON, or is a malformed After Call or First Alert event. Answer 400."""


class PayloadTooLargeError(WebhookPayloadError):
    """The webhook body is larger than ``max_bytes``. Answer 413."""


SIGNATURE_REASONS = {
    "missing_headers": "the webhook-id, webhook-timestamp or webhook-signature header is missing",
    "invalid_timestamp": "webhook-timestamp is not a Unix time in whole seconds",
    "timestamp_too_old": "webhook-timestamp is older than the tolerance",
    "timestamp_too_new": "webhook-timestamp is further ahead than the tolerance",
    "no_matching_signature": "no v1 signature matches the body with any of your secrets",
}


class WebhookSignatureError(IntelligenceCloudError):
    """A webhook request failed its Standard Webhooks signature check (``verify_webhook``). Answer 401 and
    do not process it.

    ``reason`` is one of ``missing_headers``, ``invalid_timestamp``, ``timestamp_too_old``,
    ``timestamp_too_new`` or ``no_matching_signature`` (the same in every SDK). The text never shows the
    secret, the signatures or the body."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"Webhook signature check failed ({reason}): {SIGNATURE_REASONS.get(reason, reason)}. "
                         "Answer 401 and do not process the request.")


_TOKEN_RE = re.compile(r"[0-9*#+]+")


def requested_numbers(body: Any) -> List[str]:
    """Every number listed under ``monitored_numbers`` anywhere in a request body."""
    out: List[str] = []
    if isinstance(body, dict):
        for key, value in body.items():
            if key == "monitored_numbers" and isinstance(value, list):
                out.extend(str(v) for v in value if str(v) not in out)
            else:
                out.extend(n for n in requested_numbers(value) if n not in out)
    elif isinstance(body, list):
        for value in body:
            out.extend(n for n in requested_numbers(value) if n not in out)
    return out


def extension_conflict_numbers(message: str, requested: Optional[List[str]] = None) -> List[str]:
    """The requested extensions that the server's 409 message names. Nothing else from the message
    is kept."""
    wanted = set(requested or [])
    seen: List[str] = []
    for tok in _TOKEN_RE.findall(message or ""):
        if tok in wanted and tok not in seen:
            seen.append(tok)
    return seen
