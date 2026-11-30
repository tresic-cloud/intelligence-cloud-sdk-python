"""Intelligence Cloud partner API client.

Customers with an administrator login (``client.accounts``, and ``client.companies``,
``client.users``, ...) and conversations with a user login (``client.conversations`` and
``client.intelligence``).
"""
from ._base import Page, unwrap
from ._version import __version__
from .accounts import (
    AlertSetting,
    AlertSettings,
    ConnectorSpec,
    Customer,
    CustomerSpec,
    Member,
    PersonSpec,
    Team,
    TeamGroups,
    TeamRules,
    TeamSpec,
)
from .auth import FileTokenStore, MemoryTokenStore, Tokens, TokenStore
from .client import DEFAULT_BASE_URL, Client
from .conversations import (
    AlertBrief,
    CallBrief,
    Me,
    Reference,
    TaskBrief,
    TeamRef,
    TeamView,
    TopicsView,
    mask_number,
)
from .errors import (
    AccountError,
    ApiError,
    NetworkError,
    AuthError,
    ConflictError,
    ConnectorError,
    ConnectorTimeoutError,
    ExtensionMappingError,
    FrontlineRequiredError,
    IntelligenceCloudError,
    InvalidRequestError,
    MfaRequiredError,
    NotFoundError,
    PasswordExpiredError,
    PayloadTooLargeError,
    RateLimitError,
    ValidationError,
    WebhookPayloadError,
    WrongLoginError,
)
from .intelligence import RecordingLink, WebhookTestResult
from .receiver import (
    AfterCallCall,
    AfterCallEvent,
    AfterCallLocation,
    AfterCallSummary,
    Deduplicator,
    DedupStore,
    FirstAlertEvent,
    MAX_EVENT_BYTES,
    MemoryDedupStore,
    UnknownEvent,
    parse_after_call_event,
    parse_first_alert_event,
    upsert_key,
)

__all__ = [
    "Client", "DEFAULT_BASE_URL", "Page", "unwrap", "__version__",
    "Tokens", "TokenStore", "MemoryTokenStore", "FileTokenStore",
    "IntelligenceCloudError", "InvalidRequestError", "ApiError", "NetworkError", "AuthError", "PasswordExpiredError",
    "NotFoundError", "ConflictError", "ValidationError", "RateLimitError", "MfaRequiredError",
    "FrontlineRequiredError", "ConnectorError", "ConnectorTimeoutError", "ExtensionMappingError",
    "AccountError", "WrongLoginError", "WebhookPayloadError", "PayloadTooLargeError", "WebhookTestResult", "RecordingLink",
    "AfterCallEvent", "AfterCallCall", "AfterCallSummary", "AfterCallLocation", "UnknownEvent",
    "parse_after_call_event", "MAX_EVENT_BYTES", "FirstAlertEvent", "parse_first_alert_event", "upsert_key",
    "Deduplicator", "DedupStore", "MemoryDedupStore",
    "CustomerSpec", "TeamSpec", "ConnectorSpec", "PersonSpec", "AlertSetting", "AlertSettings",
    "Customer", "Team", "TeamGroups", "TeamRules", "Member",
    "CallBrief", "AlertBrief", "TaskBrief", "TeamRef", "TeamView", "TopicsView", "Reference", "Me", "mask_number",
]
