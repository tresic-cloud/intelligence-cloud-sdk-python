# Changelog

## 0.6.0 (unreleased)

### What changed for callers

First Alert on the webhook model, and personal webhooks (IDB-3508; platform IDB-3067). Nothing breaks: older First Alert bodies parse as before, and the First Alert configuration's webhook methods keep working and now warn.

- **First Alert events:** `FirstAlertEvent.rules` lists every rule that fired, highest priority first, as `FirstAlertRule` (`id`, `name`, `priority`, `matched`: the conditions that matched; empty when the body has none). `FirstAlertEvent.recipient` is an `EventRecipient` (`user_id`) on a personal webhook's event and None on a location webhook's. `FirstAlertEvent.content` is `"restricted"` for a personal webhook of a company whose email content policy is restricted (no names, numbers, matched conditions, sentiment, summary, keywords or topics) and `"full"` otherwise; `.restricted` is the same as a boolean. `alert_id`, `rule` (from `alert.rule_name`), `location_id`, `call_id`, `timestamp`, the printed form and the duplicate key are unchanged.
- **After Call events:** `AfterCallEvent.recipient` and `AfterCallEvent.content` (and `.restricted`), the same as above; the bundled spec (docs IDB-3507) adds both fields to the After Call event and the `first_alert_triggered` event schema (rule `priority` `critical`, `high`, `medium` or `low`; call `direction` `inbound`, `outbound`, `internal`, `missed`, `forwarded` or `unknown`, values the parser passes through as sent). A location webhook's event is unchanged.
- **Personal webhook methods on `client.webhooks`:** `list_user_webhooks(location_id, user_id)` and `create_user_webhook(location_id, user_id, body)` (an admin, for a person at their location; an API key may call them), and `list_my_webhooks()` and `create_my_webhook(body)` (`/me/webhooks`: the signed-in person only; with an API key the client raises `ApiKeyNotAllowedError` before sending). They return the same webhook model as `list_location_webhooks` / `create_location_webhook`, print with the address and the secret hidden, and creates are never repeated after a 5xx. A person who is not a frontline user is refused with `ValidationError`, code `WEBHOOK_OWNER_NOT_ELIGIBLE` (422), on create and on `update_webhook(..., {"enabled": True})`.
- **Deprecated:** `client.intelligence.get_first_alert_webhook`, `set_first_alert_webhook`, `test_first_alert_webhook` and `client.first_alert.test_first_alert_webhook` issue a `DeprecationWarning` naming the replacement (a location webhook carrying `first_alert_triggered`, and `test_webhook`). The `webhook_url` field of the First Alert configuration is deprecated; the configuration methods stay for the monitored numbers. Removed no sooner than 90 days after the notice, in a new major SDK version. `accounts.offboard_customer` keeps using the old routes without a warning.
- README "Personal webhooks", "Receive First Alert", the First Alert deprecation table and "Upgrading from 0.5". The bundled spec adds the four personal webhook operations.

## 0.5.0 (2026-12-21)

### What changed for callers

Signed webhooks with one webhook model (IDB-3484), and a frontline user's own API key reads their conversation data (IDB-3186). Nothing breaks: the After Call automation methods keep working and now warn.

- **`verify_webhook(body, headers, secret, *, tolerance=300, now=None)`** checks a webhook request's Standard Webhooks signature, with no network and no client, and returns its `webhook-id` (the same on every retry and resend: drop repeats by it). It reads the raw body bytes, any header mapping or `(name, value)` pairs (`str` or `bytes`) in any case, and a `whsec_...` secret (prefix optional) or a list of secrets during a switch; it accepts any matching `v1` signature among several, compares in constant time and refuses a timestamp more than `tolerance` seconds (at least 1) from your clock; a timestamp with a leading `+` or `-` is `invalid_timestamp`, as on the platform. Failures raise the new **`WebhookSignatureError`** with `.reason` (`missing_headers`, `invalid_timestamp`, `timestamp_too_old`, `timestamp_too_new`, `no_matching_signature`): answer 401. A bad secret, no secret, a parsed body or a tolerance under 1 second raise `InvalidRequestError`; no error shows a secret, a signature or the body. Shared vectors in `tests/unit/fixtures/webhook_signature_vectors.json` (the Standard Webhooks specification example and the platform signing library's cases), the same in every SDK.
- **Webhook methods on `client.webhooks`**: `list_location_webhooks`, `create_location_webhook` (its reply carries the first signing secret), `get_webhook`, `update_webhook`, `delete_webhook`; signing secrets `list_webhook_signing_secrets`, `create_webhook_signing_secret` (the previous secret keeps signing for 24 hours), `get_webhook_signing_secret`; `test_webhook`; the delivery log `list_webhook_deliveries` / `iter_webhook_deliveries` (cursor pages, `status` filter), `get_webhook_delivery` (with its attempts) and `resend_webhook_delivery`. Replies that carry a webhook address or a signing secret print with both hidden. Webhook create, test send and resend are not repeated after a 5xx or a lost answer. `create_webhook_signing_secret` sends an `Idempotency-Key` (a key you pass must be non-blank ASCII without control characters: `InvalidRequestError` otherwise, nothing sent) and is retried: when the API answers `409 SECRET_ALREADY_CREATED` (an earlier try made the secret), it reads and returns that secret; a `Location` that does not name a secret of this webhook raises the `ConflictError` instead. `ConflictError.location` carries the reply's `Location` header. The routes answer 404 until your platform has them on.
- **Deprecated:** `client.webhooks.get_after_call_webhook`, `save_after_call_webhook`, `test_after_call_webhook` and `client.intelligence.get_after_call_webhook`, `set_after_call_webhook`, `test_after_call_webhook` issue a `DeprecationWarning` naming the replacement. The platform removes their routes no sooner than 5 April 2027; a major SDK version removes the methods then. `accounts.offboard_customer` keeps using the old route without a warning.
- **Testing module:** `sign_webhook(body, secret, *, webhook_id=None, timestamp=None)` returns the signed headers the platform would send, for testing a receiver.
- README "Configure", "Verify the signature", "Upgrading from 0.4"; `examples/signed_webhooks.py` (create, keep the secret, switch secrets, test, resend failures); `examples/webhook_receiver.py` checks signatures when `IC_WEBHOOK_SECRET` is set. The bundled spec adds the twelve webhook operations.
- **Conversation data is available with the user's own key.** A frontline user (for example your integration user) creates their own API key on the web app's API Keys page. The key acts exactly as that person, conversation data included: `Client(api_key=...)` with it runs `client.conversations` and `client.intelligence` (calls, transcripts, tasks, alerts, Insights) and sees what that person sees. The SDK already decided by the person's role, not by how the client signs in, so no code changes. Admin keys still get no conversation data (`WrongLoginError`, `FrontlineRequiredError`), as before.
- **Password sign-in is unchanged:** deprecated, and retired on 31 March 2027. Conversation integrations should move to the user's own key before then.
- **Testing module:** `FakeAPI.client(role="user", as_user=..., api_key=...)` returns a client that sends that person's own key and reads their calls, alerts, tasks and Insights, as their password login does. A key client needs `role="user"` for `as_user`, even when that is the fake's default role (`InvalidRequestError`, "as_user needs role='user'"). `FakeAPI.new_api_key()` makes a new fictional key; one key belongs to one login (a person may own several), so giving one key for another login raises `InvalidRequestError`. Deactivating a person or their company revokes their keys for good (`401 API_KEY_INVALID`), as on the platform; reactivating does not bring them back. A key client without `role="user"` still acts as the reseller admin.
- `WrongLoginError` and `FrontlineRequiredError` texts now point to a frontline user's own API key, and the account-helper text asks for an administrator's API key (the same texts in every SDK). The docstrings of `Client`, the conversation layer and `accounts.add_integration_user`, and the README point to the person's own key. The examples read `IC_USER_API_KEY` for conversation data (`IC_USER_EMAIL` and `IC_USER_PASSWORD` still work, deprecated).

## 0.4.1 (2026-12-12)

### What changed for callers

The three SDKs now behave the same way with an API key.

- **A client with no credentials fails when it is built.** `Client()` with no `api_key`, no `IC_API_KEY` and not both `email` and `password` raises `InvalidRequestError` ("Give api_key (or set IC_API_KEY), or email and password."). It used to fail at the first request with `AuthError`. An empty email or password counts as missing.
- Documentation: `ApiKeyNotAllowedError` and the README no longer list security settings among the requests no key may make. A key may read a company's security settings (`get_company_security_settings`); changing them is not part of the published API.

## 0.4.0 (2026-12-12)

### What changed for callers

- **API key sign-in.** `Client(api_key=...)`, or `Client()` with the key in `IC_API_KEY`, sends `Authorization: Bearer <key>` on every request: no sign-in, token store, renewal or sign-in wait. The key acts as its user, with that user's permissions; the account layer needs a full-access key of a reseller admin. `api_key` with `email` or `password` raises `InvalidRequestError`, as does `api_key` with `token_store`. `client.auth_method` is `"api_key"` or `"password"`.
- **The key is checked before any request** for shape and checksum (`icl_<env>_<id>_<secret>_<checksum>`); a key that fails raises `InvalidRequestError`, whose text never shows it. Nothing is trimmed. Shared vectors in `tests/unit/fixtures/api_key_vectors.json`, the same in every SDK.
- **With a key, a 401 is final:** `AuthError` with code `API_KEY_INVALID` (not valid, expired, revoked, or its user deactivated), never retried. A 503 is retried as before.
- **New `ApiKeyNotAllowedError`** (403 `API_KEY_NOT_ALLOWED`), with `.operation` as `"<METHOD> <path template>"`. Raised before sending for the requests no key may make: sign-in, `mfa_enforced` on `update_company` and `get_companies_mfa_summary`; otherwise from the platform's answer (today `list_products` and `list_connector_types`, which are sent, so they work once the platform opens them to keys). `login()` and `logout()` raise `InvalidRequestError` on a key client.
- **Keys never appear in printed forms:** error texts (`str`, `server_message`, `public_message`) show `icl_` keys as `icl_<env>_<id>_[REDACTED]`; `repr(client)` leaves the key out.
- **Password sign-in is deprecated** and will be retired on 31 March 2027. It works as in 0.3.0 and issues one `DeprecationWarning` per process. Conversation reads keep it until API keys for conversation data are available.
- **`CustomerSpec.mfa_off` is deprecated.** With a key, `create_customer` raises `ApiKeyNotAllowedError` before any request; with a password it works and issues a `DeprecationWarning`. `MfaRequiredError`'s text now points to API keys.
- **Testing module:** `FakeAPI.client(api_key=FAKE_API_KEY)` returns a key client that acts as the reseller admin; the fake answers `403 API_KEY_NOT_ALLOWED` to a key for sign-in, the MFA and security settings, the product list and the connector-type list, and `401 API_KEY_INVALID` (with `WWW-Authenticate`) for `FAKE_REVOKED_API_KEY`. New exports `FAKE_API_KEY`, `FAKE_REVOKED_API_KEY`.
- Live suite: the admin tests run with `IC_API_KEY` when set, and check the platform's refusal of `mfa_enforced`. Examples read `IC_API_KEY` for administrator work. README "Credentials" and "Upgrading from 0.3".

## 0.3.0 (2026-12-01)

### What changed for callers

- **Bad input never reaches the network.** Every helper of `client.accounts` and `client.conversations` checks its arguments before it signs in or sends anything. A 40-day window, `limit=500` or `alerts(status=...)` raise `InvalidRequestError` with no request made, even with the network down, and cost no sign-in.
- **Token renewal never resends a refresh token that may have been used.** It is sent again only after a 429 or a network failure that provably never left (no connection, no free pooled connection, a request that could not be written); after a 5xx, a timeout after sending or an unreadable answer the client signs in instead. Sending a used refresh token ends every session of the login.
- **`Client(deadline=120)`** bounds one API request, with its sign-in, renewal, retries and waits; when the time left cannot cover the next wait it stops at once (`RateLimitError`, `NetworkError` kind `"timeout"`, or the last 5xx). Each attempt gets at most `timeout` split across httpx's phases. `clock=` replaces the clock in tests.
- **Arguments are read once and type-checked.** A generator passed as `teams`, `user_ids` or `phrases` is read a single time; a value of the wrong type anywhere in a spec or argument raises `InvalidRequestError` before any request.
- **One retry policy, written down** (README "Retries"). Network failures and 5xx are now retried on sign-in too, and on token renewal when the request never left. A 429 whose `Retry-After` is longer than the wait limit raises `RateLimitError` at once with `.retry_after` (a sign-in 429 with `Retry-After: 120` used to wait 60 seconds and then fail). User creation keeps retrying with its idempotency key.
- **One error tree in every SDK language** (README "Error handling"). `ApiError.server_message` holds the server's text; `.message` stays as an alias. `NetworkError.request_sent` says whether the request left. `AccountError.find(ErrorType)` returns the first error of that type in the cause chain: a clashing line is `AccountError` → `ExtensionMappingError` → `ConflictError`.
- **Events: store by call id and upsert.** A later After Call delivery for the same call can carry newer data. `Deduplicator.seen(event)` only checks whether this exact delivery (same event type, location, call id and canonical-JSON content) was remembered; `Deduplicator.remember(event)` records it and is called after your durable write, so a delivery whose storage failed is processed when it is retried. Both take an event, a parsed body or raw bytes; a plain id is refused. Newer data is never hidden. New `upsert_key(event)` (also `Deduplicator.upsert_key`) returns the call id (or alert id) to store under. The README receiver section and `examples/webhook_receiver.py` follow this.
- **First Alert payload is not final.** `parse_first_alert_event` accepts any id of letters, digits, `-` and `_` up to 128 characters (it used to accept only UUIDs and lower-cased them); the first of `alert_id`, `alert.id`, `id` that is present decides; it keeps reading rule, location, call and time from today's shapes, and `raw` holds the whole payload.
- **`intelligence_cloud.testing`**: a supported fake API for your tests and CI. `FakeAPI.client(role="admin" | "user")`, fictional seed data (`seed_customer`, `seed_calls`), failure knobs (`connector_outcome`, `fail_next` for each HTTP and network failure, `fail_write`, `network_down`, `rate_limit`, `expire_access_tokens`), a request log and `auth_log`, refresh-token reuse that ends every session as on the platform, and strict refusal of requests the published spec does not define, including value types, enums and formats of top-level fields. README "Testing your code" lists the whole supported surface.
- **Path arguments are checked at the one place paths are built**: a value of `.`, `..`, or with `/`, `\`, `?`, `#`, `%`, whitespace or control characters, or longer than 128 characters, raises `InvalidRequestError` before any request (0.2.0 let `".."` collapse the URL, so `deactivate_company_user(cid, "..")` reached the company). Free-text and number arguments must be real strings of at most 200 characters.
- **Delivery keys use RFC 8785 (JSON Canonicalization Scheme)** over the event as the SDK reads it, so every SDK computes the same key; bodies that are not I-JSON (duplicate keys, NaN, Infinity, lone surrogates) raise `WebhookPayloadError`. New `canonical_json` in `intelligence_cloud.receiver`. Shared test vectors ship in `tests/unit/fixtures/` (the sdist).
- **One After Call parse rule:** an event is refused exactly when a field the published schema marks required is missing or has the wrong JSON type; optional fields of the wrong type read as None; `call_date` and `timestamp` read as None when their text is not a date (they used to refuse the event).
- **One Retry-After rule:** only decimal seconds count; anything else means the client's own backoff. `RateLimitError.retry_after` is a float or None.
- **A passed `Customer` is kept current:** helpers check it against the live location list (one request) and re-read it when it differs; group and rule ids are read live for the teams they touch; a Customer carrying another company's locations is refused. `Customer.refreshed_at` is new.
- Testing module: `fail_next(..., after_processing=False)` fails before the platform acts by default (a renewal's 429 keeps its token); strict mode uses explicit patterns for numbers, dates, date-times and uuids and checks body enums and formats (the generator now keeps them in the bundled spec); secret-named values are masked in the request log.
- **Whole-value checks and one path rule:** every pattern validates the whole value (a trailing newline no longer passes); a path argument is 1-128 code points with no `/ \ ? #` `%`, control characters or whitespace, never trimmed.
- **Event safety:** bodies nested deeper than 64 levels are refused (`WebhookPayloadError`) without recursion; `call.id`, `location_id` and First Alert ids must be plain ids (`[A-Za-z0-9_-]{1,128}`); an event with no string `type` has the delivery-key prefix `unknown`.
- **Top-level body types are checked before sending** for every generated method and helper; allowed values (enums) are left to the platform, so a connector type the spec does not list still reaches the API. The account layer no longer reads the connector-type list before a connector write.
- **Sign-in is not retried after a timeout or reset once the request was sent** (still after a failure that never left, a 5xx, or a 429 within the wait limit).
- **Secrets stay out of tracebacks:** request bodies, headers and webhook addresses travel in types whose printed form hides secret-named values and URL paths; the refresh token stays inside `Tokens`.
- `license_report` reads the customer once; a team read earlier in the same helper call is not read again.
- **Typed account results:** `license_report`, `activate_alerts`, `sync_lines`, `remove_user` and `offboard_customer` return frozen dataclasses (`LicenseReport`, `AlertActivation` with `NoManagerTeam`, `LineSyncReport` with `TeamLines` and `LineDiff`, `RemovalSummary`, `OffboardSummary`) with the same field names in every SDK; they still support `result["key"]`, `"key" in result`, `.get()` and equality with a dict, and `to_dict()`.
- **Lines** must be the whole value `+?[0-9*#]{1,32}`; anything else (a space, a dash) raises `InvalidRequestError` before any request.
- **Out-of-order deliveries:** `is_older(event, stored)` compares the events' own timestamps; the receiver flow is parse, seen, compare with what is stored, upsert, remember. When two deliveries carry the same timestamp, the later arrival wins.
- `Member.teams` lists every team the person is on after the call; `conversations.teams()` lists teams first (in name order) and Management last; error messages name the parameters as the caller wrote them (`number`/`search` for `calls`).
- A connector found still settling when a helper runs again is checked again and restarted once if it does not settle.
- Testing module: `requests` logs every request with what answered it (`answer`); `auth_log` logs every sign-in and renewal attempt; `connector_outcome` applies to connection attempts made after it is set, and `settle_connector` settles a waiting one; `client(as_user=...)` signs in as a seeded person (`seed_customer` returns `people`); `seed_calls(recording=..., topics=...)`; `fail_next(sign_in=...)`; strict mode off lets an unlisted connector type through. Shared behaviour scenarios in `fake_behaviour_vectors.json`.
- Connector waits count the check intervals as well as the clock, so a replaced `sleep` (tests) cannot spin for the whole timeout.
- README: "Retries" with worst-case blocking time, "Testing your code", "Running helpers from more than one process", "How many requests" (pinned by a test), the error tree. SDK documentation links now point to the SDK pages (https://docs.intelligence.cloud/sdk/, /sdk/quick-start, /sdk/reference, /sdk/events, /sdk/configuration, /sdk/downloads); API links stay https://docs.intelligence.cloud/api and https://docs.intelligence.cloud/reference. The examples ship in the source distribution, not the wheel, and the README says so. Package metadata links to the SDK pages, with "Changelog" on https://docs.intelligence.cloud/sdk/downloads.
- Examples use one fictional customer, Riverbend Auto Group, and the variables `IC_ADMIN_EMAIL` / `IC_ADMIN_PASSWORD` and `IC_USER_EMAIL` / `IC_USER_PASSWORD` (`IC_DATA_*` still read by the examples as a fallback).

### Breaking changes

| 0.2.0 | 0.3.0 |
|---|---|
| `Client(base_url, email, password, token_store, timeout, ...)`, positional | `Client(email, password, *, base_url=..., token_store=..., timeout=..., ...)`: only email and password by position |
| `MfaRequiredError` derived from `IntelligenceCloudError` only | It is an `AuthError` (status 200, code `mfa_required`): an `except AuthError` now catches it |
| `ConnectorTimeoutError` was not a `ConnectorError` | It is: an `except ConnectorError` now catches timeouts too (put `except ConnectorTimeoutError` first to tell them apart) |
| `FrontlineRequiredError` derived from `IntelligenceCloudError` only | It is a `WrongLoginError` |
| `activate_alerts`, `license_report`, `sync_lines`, `remove_user` and `offboard_customer` returned dicts | Typed results; reading them by key still works, but code that mutates them or checks `isinstance(result, dict)` breaks |
| A line with a space or a dash was sent | Refused before sending |
| `conversations.teams()` listed Management first | Teams first, Management last |
| `Deduplicator.is_duplicate(event_or_call_id)` checked and recorded in one call, keyed on the call id | Removed, with no alias: `seen(event)` checks, `remember(event)` records after your write. A plain id raises `InvalidRequestError` |
| A custom `DedupStore` needed `add(key) -> bool` | It needs `has(key) -> bool` and `add(key)` |
| No overall time limit | `deadline=120` seconds per API request (sign-in, renewal, retries and waits included); raise it for long Retry-After waits |
| A path argument such as `".."` reached the API | Refused before any request (see the path rule) |
| `parse_after_call_event` refused a `call_date` or `timestamp` that was not a date | Accepted; the field reads as None. Refused only for a missing or wrongly typed required field |
| `AfterCallCall.call_date` and `AfterCallEvent.timestamp` were always set | Optional (None when the text is not a date) |
| Retry-After values such as `" 5"` or `"1e2"` were honoured | Treated as absent: backoff applies |
| Bodies with duplicate keys or NaN were parsed | Refused with `WebhookPayloadError` |
| Ids such as `" a"` were trimmed, and `"a\n"` passed | Refused, never trimmed |
| A body value of the wrong JSON type was sent | Refused before sending |
| Event `call.id` / `location_id` could be any string | Plain ids only; deeper than 64 levels refused |
| An id inside an app link could be any string | Links carry only ids of letters, digits, `-` and `_`; `reference()` refuses others and briefs with such an id get `link=None` |
| `parse_first_alert_event` refused non-UUID ids and lower-cased ids | Ids of letters, digits, `-` and `_` (at most 128), kept as sent |
| A sign-in 429 always waited `login_rate_limit_wait` once | It waits only when `Retry-After` fits in that limit; otherwise raises at once |
| Conversation and account helpers signed in before checking arguments | They check first; with a bad argument no request is sent (your mocks may see fewer requests) |

## 0.2.0 (2026-11-29)

Two new layers. `client.accounts` replaces `client.workflows`; `client.conversations` is new. Every generated resource method and every `client.intelligence` helper keeps its name and behaviour.

- **Account layer, `client.accounts`** (administrator login): create and maintain a customer on Base User and Base Manager licenses. A customer is a company with teams and a `<Company> - Management` location. Each team gets its own connector, five groups (Customer Threats, Upset Customers, Low Sentiment Calls, Insights Hub Access, Insights Hub Weekly Reports) and three alerts (Customer Threat, Upset Customer, Low Sentiment), each routed to its group. Management gets its own connector, which captures the managers' own lines, and the weekly reports group; it has no alerts. Helpers: `create_customer`, `get_customer`, `add_team`, `set_alerts`, `set_connector`, `add_base_user`, `add_base_manager`, `add_integration_user`, `change_license`, `move_user`, `change_line`, `remove_user`, `activate_alerts`, `send_invitations`, `list_members`, `license_report`, `sync_lines`, `offboard_customer`.
- Every account helper finds what exists before it writes: a second run with the same input writes nothing. A helper that stops part-way raises `AccountError` with the step, the result so far and the cause.
- A customer can be created without the phrase lists: Low Sentiment and every group are created, `Customer.pending` lists the two phrase alerts, and `set_alerts` creates them when the lists arrive. `AlertSettings` sets the phrases and the sentiment level of each alert; `None` keeps what is there. Alerts are created switched off; `activate_alerts` switches them on for every team, and lists under `no_manager` the teams whose alert groups have no Base Manager (their alerts show in the app only). (Corrected in 0.3.0: this entry first said alerts came on only where each group had a manager.)
- Alert email is off for every person the helpers create, managers included (0.1.x switched it on for managers). Insights Hub "monitor all numbers" stays off.
- `ConnectorSpec(type, config, name=None, timeout=600)` takes any connector type the API accepts with that type's own settings; `ConnectorSpec.netsapiens(api_url, domain, api_key)` is the shortcut for the documented one. Values whose names contain key, secret, token or password are hidden when the spec is printed. `add_team` requires a connector; `set_connector` attaches one to a customer created without it.
- **Conversation layer, `client.conversations`** (the person's own login): `me`, `teams`, `calls`, `brief`, `transcript`, `recording_link`, `caller_history`, `open_tasks`, `alerts`, `alert`, `team_view`, `topics`, `reference`, `parse_first_alert_event`. Caller numbers are masked to their last four digits unless the client is created with `mask_numbers=False`. Windows are at most 31 days and lists at most 200 (`caller_history` 50), checked before any request. Printing a `CallBrief` or `AlertBrief` shows only its id and time.
- **Network failures raise `NetworkError`** (an `ApiError` with status 0) in place of the HTTP library's own error, which held the request: a request can hold a password, a token or a connection key.
- `CallBrief.link`, `AlertBrief.link` and `reference()` give the call or alert page in the app. `Client(app_url=...)` sets the app address (https only; default `https://app.intelligence.cloud`).
- A connector that does not become active stops `create_customer`, `add_team` and `set_connector` with `AccountError` (step `"connectors"`, cause `ConnectorTimeoutError` or `ConnectorError`) once everything else is built; run again to finish.
- `add_base_user`, `add_base_manager` and `add_integration_user` refuse a person already set up with another license; `change_license` converts. `change_license` and `move_user` continue from where an earlier run stopped.
- `parse_first_alert_event` and `FirstAlertEvent` parse the First Alert webhook, beside `parse_after_call_event`.
- New errors: `AccountError` and `WrongLoginError` (an account helper with a user login, or a conversation helper with an administrator login).
- Examples: `examples/create_customer.py` replaces the provisioning example; `examples/my_day.py` shows the conversation layer.

Removed in 0.2.0, with no aliases:

| 0.1.x | 0.2.0 |
|---|---|
| `client.workflows` | `client.accounts` |
| the 0.1.x provisioning helper and its spec and result types | `create_customer`, `CustomerSpec`, `Customer` |
| `ConnectorSpec(api_url, domain, api_key)` | `ConnectorSpec.netsapiens(api_url, domain, api_key)`, or `ConnectorSpec(type, config)` |
| `threat_phrases` | `alerts` (`AlertSettings`: phrases and sentiment level per alert) |
| the 0.1.x customer read-back helper | `get_customer` |
| `add_frontline_user` | `add_base_user` |
| `add_manager` | `add_base_manager` (own line now captured at Management; alert email now off) |
| the 0.1.x alert activation helper | `activate_alerts` |
| `change_user_extension` | `change_line` |
| `list_frontline_users`, `list_managers`, `list_integration_users` | `list_members(license=...)` |
| `sync_numbers` | `sync_lines` |
| the 0.1.x user result type, `UserSpec`, `LocationSpec` | `Member`, `PersonSpec`, `TeamSpec` |
| "Manager Alerts" group, two rules | Three groups and three rules per team |

A customer built with 0.1.x is not converted automatically: `get_customer` lists what its layout is missing in `Customer.pending`.

## 0.1.1 (2026-11-29)

- Insights Hub "monitor all numbers" is never switched on. `provision_seat_customer` used to set `monitor_all_numbers` to true; it now leaves it off and switches it off where an earlier run switched it on. Insights Hub covers the lines listed for the location, which `add_frontline_user` already adds. Re-run `provision_seat_customer` for customers set up with 0.1.0.

## 0.1.0: Base Intelligence Seat manager lines (2026-11-18)

- On the Base Intelligence Seat a manager's own phone line is not captured. `add_manager(customer, user, *, activate_alerts=True)` no longer takes `own_extension` (`activate_alerts` is keyword-only, so an extension passed positionally raises `TypeError`): a manager is mapped to exactly the end-user lines at the location, and their own extension is never mapped, nor added to First Alert or Insights Hub.
- `sync_numbers` sets every manager's mapping to exactly the lines (as for integration users); a number on a manager that is not a line is removed.

## 0.1.0: review changes (2026-11-17)

- Licence: the Intelligence Cloud SDK Licence (Copyright (c) 2026 Creo Solutions, Inc. d/b/a Tresic), the same text in every SDK: partners, their customers and contractors may use, copy, modify and distribute the SDK solely to access Intelligence Cloud; provided as is.
- **Python 3.10 or later, `httpx` 0.27 or later.** The package ships `py.typed`.
- `provision_seat_customer` never adopts a company by its name alone. Pass `SeatCustomerSpec.company_id` (store it from the first run). Without it, a same-named company is used only when its primary contact email is `admin_email`; otherwise `ConflictError` (code `company_name_conflict`) is raised before anything is written. New helper `companies.find_companies`.
- Integration users: `add_integration_user` (password sign-in, tagged `department: "integration"`, all products, both groups, alert email off, every line) and `list_integration_users`. Integration users are never counted as seats or managers and get every new line. A manager now needs all three products.
- `remove_user` releases only an end user's line, and only when no other end user holds it. Removing a manager, an integration user or anyone holding several lines never takes a line off anyone else. `sync_numbers` counts as lines only end users holding exactly one number.
- `SeatCustomer.exclude_user_ids` / `exclude_emails`: users every workflow ignores.
- `offboard_customer`: pause the After Call webhook, clear the First Alert webhook, stop the connector, deactivate integration users, deactivate the company.
- Connectors are matched on their phone-system domain. A re-run updates a connector in `error`, stopped or changed with the settings passed (including a new key) and restarts it; it never creates a second one.
- `parse_after_call_event` returns `UnknownEvent` for event types it doesn't handle, and takes `max_bytes` (256 KB, `MAX_EVENT_BYTES`; `PayloadTooLargeError` above it).
- Token stores may implement `lock()` for sharing tokens across processes; new `FileTokenStore`. A 429 on renewal retries the same refresh token instead of signing in.
- `Retry-After` is honoured up to 60 seconds; a longer one raises `RateLimitError` at once. `Client(login_rate_limit_wait=60)` makes the sign-in wait configurable.
- `Client(keep_unknown_fields=True)` keeps response fields the reference doesn't list yet on customer-lifecycle reads (never sign-in links; conversation-data reads always keep only documented fields).
- `base_url` must be https (http only for localhost). A `datetime` without a time zone is refused. Alert `numbers` send North American numbers as their last 10 digits.
- Exception text carries only the status, code and request id (plus text the SDK wrote); the server's text stays on `.message`.
- Examples: receivers read their path token from the environment and refuse one shorter than 32 characters; the After Call receiver caps bodies at 256 KB, stores each call id in a persistent queue before answering and reads the call before using it. `examples/after-call-sample.json` for local tests.
- `tools/generate.py` takes the spec path (required) and `--check`.

## 0.1.0 (2026-11-16)

First release.

- Client with email and password sign-in for a dedicated integration user, automatic token renewal (single-use refresh tokens, renewal serialised across threads) and a pluggable token store.
- One method per API operation, grouped by reference section, with `iter_*` paging.
- Filters checked before sending: unknown filters, date-only values, enum values, up to 25 numbers and 50 location ids.
- Responses carry only the fields in the published reference.
- Read-merge-write helpers for every full-replacement write.
- User create with an idempotency key and recovery when a refused create left the user behind.
- Connector create, reactivate and deactivate wait for the final status, checking every 10 seconds for up to 10 minutes (`timeout=`, `ConnectorsAPI.check_interval`).
- Base Intelligence Seat workflows: provision a customer, add managers and end users, change an extension, remove a user, list users by type, sync numbers.
- Workflows email each user's invitation last, after their lines are mapped. Alert rules are created switched off and come on with the first manager (`activate_seat_alerts`).
- Conversation intelligence: calls, transcripts, recording links, alerts, tasks, insights.
- After Call and First Alert webhook configuration, After Call event parsing and de-duplication.
- New calls and alerts reach you on the After Call and First Alert webhooks (2026-11-17). `examples/alert_webhook_receiver.py` is a First Alert receiver: it reads only the alert id, answers at once and fetches the alert and its call with `get_alert(alert_id, with_call=True)`. The README covers a one-off catch-up after an outage.
