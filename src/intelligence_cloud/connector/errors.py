"""What the assistant sees when a tool cannot answer: a status, a stable code and one plain sentence.

Never the server's own text, a URL, a token, an argument the person typed, or a traceback. Every exception
a tool raises goes through :func:`public_error`; anything it does not recognise becomes ``internal``.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..errors import (
    ApiError,
    AuthError,
    InvalidRequestError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    ValidationError,
    WrongLoginError,
)
from . import policy


class ConnectorError(Exception):
    """A refusal the connector wrote itself. ``str()`` is the plain sentence only."""

    def __init__(self, code: str, message: str, status: int = 0):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(message)


class SignedOut(ConnectorError):
    def __init__(self, message: str = policy.SIGNED_OUT):
        super().__init__("signed_out", message, 401)


class ReadOnlyViolation(ConnectorError):
    """Raised by the transport guard: the connector tried to send something other than a read."""

    def __init__(self) -> None:
        super().__init__("not_read_only", "The connector only reads. That request was not sent.", 0)


@dataclass(frozen=True)
class PublicError:
    status: int
    code: str
    message: str

    def to_dict(self) -> dict:
        return {"error": {"status": self.status, "code": self.code, "message": self.message}}


def public_error(exc: BaseException) -> PublicError:
    """The safe form of any exception. Only text written here or by the connector itself is used."""
    if isinstance(exc, ConnectorError):
        return PublicError(exc.status, exc.code, exc.message)
    if isinstance(exc, WrongLoginError):
        return PublicError(403, "wrong_login", "This is not a user login. Sign in with your own user login: "
                                               "run `ic-connector login` in a terminal window.")
    if isinstance(exc, AuthError):
        return PublicError(401, "signed_out", policy.SIGNED_OUT)
    if isinstance(exc, NetworkError):
        return PublicError(0, "network", "Intelligence Cloud could not be reached. Check the network and try again.")
    if isinstance(exc, RateLimitError):
        return PublicError(429, "rate_limited", "Intelligence Cloud asked the connector to slow down. "
                                                "Try again in a minute.")
    if isinstance(exc, NotFoundError):
        return PublicError(404, "not_found", "Not found, or not something this login can see.")
    if isinstance(exc, ValidationError):
        return PublicError(exc.status, "invalid_request", "Intelligence Cloud did not accept the request. "
                                                          "Check the dates, the team and the ids.")
    if isinstance(exc, ApiError):
        if exc.status == 403:
            return PublicError(403, "forbidden", "This login cannot read that. Topics need Insights Hub access; "
                                                 "ask your provider.")
        if exc.status >= 500:
            return PublicError(exc.status, "unavailable", "Intelligence Cloud had a problem answering. "
                                                          "Try again in a few minutes.")
        return PublicError(exc.status, "refused", "Intelligence Cloud refused the request.")
    if isinstance(exc, InvalidRequestError):
        # The SDK's own text can echo an argument (a number, a team name): it is not passed on.
        return PublicError(400, "invalid_argument", "An argument was not accepted. Dates are YYYY-MM-DD or RFC 3339 "
                                                    "with a time zone, a window is at most 31 days, and ids and "
                                                    "teams must be ones this login can see.")
    return PublicError(500, "internal", "The connector could not complete that request.")
