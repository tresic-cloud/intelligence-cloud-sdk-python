# Intelligence Cloud Python SDK

Python client for the Intelligence Cloud partner API. It covers both jobs:

- **Customers** with an administrator login: the account layer (`client.accounts`) creates and maintains a customer on Base User and Base Manager licenses, beside one method per API operation (companies, locations, users, products, connectors, First Alert, Insights Hub).
- **Conversations** with a user login: the conversation layer (`client.conversations`) gives a signed-in person their own calls, tasks and alerts; `client.intelligence` reads calls, transcripts, recordings, alerts, tasks and insights; and the After Call and First Alert webhooks.

Version 0.6.0. Python 3.10 or later. One dependency: `httpx` (0.27 or later). Changes: `CHANGELOG.md`.

SDK documentation: overview https://docs.intelligence.cloud/sdk/, quick start https://docs.intelligence.cloud/sdk/quick-start, every helper https://docs.intelligence.cloud/sdk/reference, events https://docs.intelligence.cloud/sdk/events, client options and errors https://docs.intelligence.cloud/sdk/configuration, downloads and versions https://docs.intelligence.cloud/sdk/downloads. The API itself: the guide https://docs.intelligence.cloud/api and the API reference https://docs.intelligence.cloud/reference, built from https://docs.intelligence.cloud/openapi.yaml.

## Install

```bash
pip install intelligence-cloud          # or: uv add intelligence-cloud
```

The import name is `intelligence_cloud`.

Alternative, from the source download:

```bash
unzip python.zip && cd python
pip install .            # or: uv pip install .
```

The examples are not in the wheel. They ship in the source distribution (`pip download --no-binary :all: --no-deps intelligence-cloud`, then unpack it) and in the source repository linked from the package page. From an unpacked source distribution: `uv run --with httpx --with-editable . python examples/whoami.py`.

## Credentials

**Customer and user management uses an API key.** `Client(api_key=...)`, or `Client()` with the key in the `IC_API_KEY` environment variable, sends the key on every request: there is no sign-in, token or renewal. A key acts as the user it belongs to, with that user's permissions; the account layer needs a full-access key that belongs to a reseller admin. To get a key, email support@tresic.cloud.

**Signing in with an email and password is deprecated** and will be retired on 31 March 2027. It still works in 0.6.0 and the client issues a `DeprecationWarning` once. Conversation reads (`client.conversations`, `client.intelligence`) are available with the user's own key: a frontline user (for example your integration user) creates their own API key on the web app's API Keys page, and that key acts exactly as they do, conversation data included (calls, transcripts, tasks, alerts, Insights). A frontline user's email and password still work for conversation reads until 31 March 2027 (deprecated); such a user's company needs MFA off for it (ask support@tresic.cloud).

Use one client per credential:

| Credential | Role | Use it for |
|---|---|---|
| API key of a reseller admin (full access) | `reseller_admin` | `client.accounts`, `client.companies`, `client.users`, ... |
| A frontline user's own API key | `frontline_user` | `client.conversations` and `client.intelligence` (calls, alerts, tasks, insights): what that person can see |
| Frontline email and password (deprecated) | `frontline_user` | The same, until 31 March 2027 |

**With an API key:**

- A 401 is final (`AuthError`, code `API_KEY_INVALID`: the key is not valid, has expired, was revoked or its user was deactivated). The client never retries it. A revoked key stops working within 30 seconds.
- A request no key may make raises `ApiKeyNotAllowedError`; `.operation` names it (`"PATCH /companies/{companyId}"`). The client raises it before sending for the ones it knows: sign-in, the MFA settings (`mfa_enforced` on `update_company`, `get_companies_mfa_summary`) and a person's own webhooks (`list_my_webhooks`, `create_my_webhook`). Other refusals (today `list_products` and `list_connector_types`) come from the platform's answer. `login()` and `logout()` raise `InvalidRequestError`.
- The key is checked for shape and checksum when the client is built (`InvalidRequestError`, which never shows the key). Nothing is trimmed: a copied newline fails the check.
- The key never appears in `repr(client)` or any error: `icl_` keys are shown as `icl_live_<id>_[REDACTED]`. `client.auth_method` is `"api_key"` or `"password"`.
- Keep the key in a secrets manager, one key per system. Never put it in source code, a repository, a ticket, chat or email. If it may have been exposed, email support@tresic.cloud to have it revoked at once.

Admin logins and admin keys get empty lists from the conversation-data endpoints by design: read conversation data with a frontline user's own key. `client.intelligence` checks the role once and raises `FrontlineRequiredError` instead of returning empty data. `client.conversations` raises `WrongLoginError` for an administrator login, and `client.accounts` raises it for a user login.

Keep credentials out of source code. Read them from your secret store or environment. Report security issues to **security@tresic.cloud**.

```python
import os
from intelligence_cloud import Client

admin = Client()  # reads IC_API_KEY
data = Client(api_key=os.environ["IC_USER_API_KEY"])  # a frontline user's own key: conversation reads
```

`Client(email=None, password=None, *, api_key=None, base_url="https://app.intelligence.cloud/api/v1", token_store=None, timeout=30, ...)`: `api_key` or email and password (never both; with none of the three, `IC_API_KEY` is read), everything else by keyword; `token_store` is for password sign-in only; also `user_agent=` (prefixed to the SDK's own), `max_retries=3`, `login_rate_limit_wait=60` (seconds; `0` raises `RateLimitError` at once, better inside a web request) and `keep_unknown_fields=False` (see "Rules the SDK applies for you"), `mask_numbers=True` and `app_url="https://app.intelligence.cloud"` (see "Conversation layer"), and `deadline=120` (see "Retries"). Two options are **test hooks**: `sleep=` (default `time.sleep`) is called for every wait (retries, Retry-After, connector checks), and `clock=` (default `time.monotonic`) is read for the deadline; pass your own to run waits instantly or drive time in a test (`intelligence_cloud.testing` passes a no-op `sleep`). `timeout=` is the per-attempt HTTP timeout; it is not the connector settle timeout, which `ConnectorSpec.timeout` sets. `base_url` must be `https://` (`http://` only for `localhost`). If you pass your own `transport=`, keep certificate verification on.

### Sign-in, tokens and sign-out (email and password, deprecated)

None of this applies to a client with an API key.

- The client signs in on first use and keeps the access and refresh tokens in memory.
- Sign-in is limited to 5 per minute per IP. Sign in once per job and reuse the client. On a 429 at sign-in the client waits `login_rate_limit_wait` seconds (60) once.
- On a 401 the client renews the token once and retries. Refresh tokens are single-use: the new pair is stored before it is used and an old refresh token is never sent again. Renewal is serialised with a lock, so threads sharing a client renew once. A 429 on renewal is waited out and the same refresh token is sent again; it never turns into a sign-in.
- To keep tokens across runs, pass a `token_store` with `get()` and `set(tokens)`. Store tokens like passwords.
- **Several processes, one integration user** (workers, serverless, a cron job next to a web app): use one shared store that also has `lock()`, a context manager holding a lock across processes. The client signs in and renews inside it and re-reads the store first, so two processes never send the same refresh token (a replayed refresh token ends the session everywhere). `FileTokenStore(path)` does this for processes on one machine (file mode 0600, lock file beside it). Never create a client per request.
- `client.close()` closes connections. It does **not** sign out.
- `client.logout()` signs out and **ends every session of that user, including the web app**. The SDK never calls it by itself.
- Sign-in returning `mfa_required` raises `MfaRequiredError`: "Integration users signing in with a password need MFA off for their company. Use an API key instead: see https://docs.intelligence.cloud/sdk/moving-from-0-3"

## Account layer: `client.accounts` (admin)

A customer is one company with one or more **teams** (each a location in the API) and a **Management** location named `<Company> - Management`.

- Each team has a connector to the phone system, five groups (Customer Threats, Upset Customers, Low Sentiment Calls, Insights Hub Access, Insights Hub Weekly Reports) and three alerts, each routed to its group: Customer Threat (priority high, sentiment below -20 and its phrases), Upset Customer (medium, below -20 and its phrases) and Low Sentiment (low, below -40).
- Management has its own connector, which captures the managers' own lines, and the Insights Hub Weekly Reports group for the company-wide reports. It has no alerts.
- A **Base User** has After Call on their own line at one team. A **Base Manager** has all three products, their own line at Management, every Base User line of the teams they run, and those teams' groups.

```python
from intelligence_cloud import (AlertSetting, AlertSettings, Client, ConnectorSpec, CustomerSpec,
                                PersonSpec, TeamSpec)

admin = Client()  # a full-access reseller admin key in IC_API_KEY
phone_system = ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", "riverbend.example.com",
                                        api_key=phone_system_key)

customer = admin.accounts.create_customer(CustomerSpec(
    company_id=saved_company_id,              # None the first time; store customer.company_id and pass it on re-runs
    company_name="Riverbend Auto Group",
    admin=PersonSpec("pat.lee@example.com", "Pat", "Lee", phone_number="+15555550100"),
    team=TeamSpec(name="Riverbend - Main", street="1 River Rd", city="Springfield", state="IL",
                  country="US", zipcode="62701", vertical="<vertical id or key>"),
    connector=phone_system,                   # used for the team and for Management
    alerts=AlertSettings(customer_threat=AlertSetting(phrases=threat_phrases),
                         upset_customer=AlertSetting(phrases=upset_phrases)),
))
team = customer.teams[0]

admin.accounts.add_base_user(customer, PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"), team=team, line="2101")
admin.accounts.add_base_manager(customer, PersonSpec("dana.cho@example.com", "Dana", "Cho"),
                                teams=[team], line="2001")
admin.accounts.activate_alerts(customer)    # every team; a team with no manager is listed in the result
```

- **Phrase lists come from you.** The SDK holds none; ask your Tresic contact for them. A customer can be created without them: Low Sentiment and every group are created, `customer.pending` lists `"customer_threat"` and `"upset_customer"`, and `set_alerts` creates those alerts when the lists arrive.
- **Safe to re-run.** Every helper finds what exists before it writes; a second run with the same input writes nothing. A company is never adopted by its name alone: pass `company_id` from the first run. Without it, a same-named company is used only when its primary contact email is `admin.email`; otherwise `ConflictError` (code `company_name_conflict`) is raised before anything is written.
- **Stops are reported.** A helper that fails part-way raises `AccountError` with `.step`, `.result` (so far) and `.cause`. Run it again with the same input to continue; `change_license` and `move_user` also recognise a person they left part-way. A connector that does not become active stops `create_customer`, `add_team` and `set_connector` at the end, once everything else is built: `.step` is `"connectors"` and `.cause` is `ConnectorTimeoutError` or `ConnectorError` (with `state_reason`).
- **Existing people keep their license.** `add_base_user`, `add_base_manager` and `add_integration_user` refuse (`InvalidRequestError`, before any write) a person already set up with another license; use `change_license`.
- **Alerts start switched off.** `activate_alerts` switches them on for every team. A team does not need a manager: its alerts then show in the app only, and the result lists it.
- **Alert email is off** for every person the helpers create, managers included. People switch it on in their own settings.
- **Insights Hub "monitor all numbers" stays off.** The helpers never switch it on and switch it off where they find it on.
- **Invitations go last.** People are created without one; it is emailed once their products, groups and lines are in place (`invite=False` holds it back; `send_invitations` sends it later).
- **Connectors.** `ConnectorSpec(type, config, name=None, timeout=600)` takes the phone platform as the API names it and that platform's own settings; `ConnectorSpec.netsapiens(api_url, domain, api_key)` is the shortcut for the documented one. Give the key in full each time: it is sent when a connector is created or repaired and is never kept, logged or shown when the object is printed (any setting whose name contains key, secret, token, password, pwd, credential or auth is hidden, at any depth). A new connector is checked every 10 seconds until it settles; its status is recorded on the team (`connector_status`, `connector_state_reason`). A re-run with a corrected key repairs a connector in `error`; it never creates a second one.

| Helper | Does | Returns |
|---|---|---|
| `create_customer(spec)` | Company with all three products, SSO domain claim (optional), first team and Management, connector on each (if given), groups, alerts (switched off), Insights Hub | `Customer` |
| `get_customer(company_id)` | Reads the layout back; a layout it does not recognise is listed in `pending` | `Customer` |
| `add_team(customer, team, connector, *, alerts=None)` | A further team with its connector, groups, alerts (copying the first team's phrases and levels unless `alerts` sets them) and Insights Hub | `Team` |
| `set_alerts(customer, alerts, *, team=None)` | Phrases and sentiment levels on one team or all; `None` keeps what is there; alerts keep their on or off state | rule ids changed |
| `set_connector(customer, connector, *, team=None)` | Attaches a phone system to the named team, or the first team and Management; refuses where an active one exists | `list[Team]` |
| `add_base_user(customer, person, *, team, line, invite=True)` | After Call, their line on the team's connector, First Alert and Insights Hub lists and the team's managers | `Member` |
| `add_base_manager(customer, person, *, teams, line=None, company_reports=False, invite=True)` | All three products on each team and Management, own line at Management, the teams' lines and groups; `company_reports=True` adds the company-wide reports group | `Member` |
| `add_integration_user(customer, person)` | A data-reading user across every team: password sign-in, tagged `department: "integration"`, every line. The user then creates its own API key on the web app's API Keys page; your integration reads conversation data with that key | `Member` |
| `change_license(customer, user_id, to, *, teams=None, line=None)` | `"base_manager"` or `"base_user"`, moving their own line between the team and Management | `Member` |
| `move_user(customer, user_id, *, from_team, to_team)` | Moves a Base User's membership and line, or swaps one of a manager's teams; call history stays with the old team | `Member` |
| `change_line(customer, user_id, old, new)` | A Base User's line: their mapping and the team's lists (a line another Base User still holds stays listed). A manager's own line at Management only | `Member` |
| `remove_user(customer, user_id, *, keep_lines=False)` | Clears groups and lines, then deactivates; `notes` names teams left with no manager in an alert group (alerts are not changed) | `RemovalSummary` (`user_id`, `license`, `released_lines`, `deactivated`, `notes`) |
| `activate_alerts(customer, *, team=None)` | Switches alerts on for every team: `switched_on` (rule ids) and `no_manager` (`NoManagerTeam`: teams whose alert groups have no manager, so their alerts show in the app only) | `AlertActivation` |
| `send_invitations(customer, *, user_ids=None)` | Sends invitations not yet sent or expired; re-sends to `user_ids` | user ids |
| `list_members(customer, *, license=None, team=None)` | Everyone, with license (`base_user`, `base_manager`, `integration`, `other`), teams and lines | `list[Member]` |
| `license_report(customer)` | People by license and the number of teams (Management not counted) | `LicenseReport` (`base_user`, `base_manager`, `integration`, `other`, `teams`, `members`) |
| `sync_lines(customer, *, dry_run=False)` | Makes every line list match the people. Someone with After Call and one line who reads back as `other` keeps their line and is listed under `other` | `LineSyncReport` (`teams`: `TeamLines` by location id, `applied`) |
| `offboard_customer(customer, *, deactivate_company=True)` | Pauses webhooks, stops every connector, deactivates integration users and the company | `OffboardSummary` |

These results are frozen dataclasses with the same field names in every SDK. They also read like the 0.2 dicts (`result["switched_on"]`, `"applied" in result`, `result.get(...)`, equality with a dict), and `result.to_dict()` gives a plain copy. A `Member` lists **every** team the person is on after the call, not only the teams named in it. A line (extension or number) must be the whole value `+?[0-9*#]{1,32}`: `"21 10"` or `"21-10"` raises `InvalidRequestError` before any request.

Every helper that takes `customer` also takes a company id. **A `Customer` is a snapshot the helpers keep current**: each helper first reads the company's location list once and compares it with the object's teams and Management (ids and active state); when anything differs it re-reads the whole layout and updates the object in place (`refreshed_at` says when). Group and rule ids for the teams a helper touches are always read live in that call, never taken from the object; a missing group stops the helper before it writes. A `Customer` carrying a location its company does not have is refused (`InvalidRequestError`). `team` is a `Team`, its location id or its name. Lines need an **active** connector: a refused mapping raises `AccountError` whose `.cause` is `ExtensionMappingError`, and no invitation is sent. An extension belongs to one location only. A line another location already holds reaches you as **`AccountError` → `ExtensionMappingError` → `ConflictError`** (message "Extension is already monitored at another location.", the clashing numbers on `.extensions`). Use `AccountError.find` instead of walking the chain:

```python
try:
    admin.accounts.add_base_user(customer, person, team=team, line="2101")
except AccountError as err:
    clash = err.find(ConflictError)          # None when the stop had another cause
    if clash:
        print("already captured at another location:", clash.extensions)
```

## Conversation layer: `client.conversations` (user login)

Use the person's own API key (or, deprecated, sign in as them). The platform decides what each call returns: a Base User gets their own calls, a Base Manager their teams'.

```python
me = Client(api_key=...)                             # the person's own key

for brief in me.conversations.calls():               # today, newest first
    print(brief)                                     # CallBrief(id=..., when=...): no content
history = me.conversations.caller_history("5555550142", limit=5)
detail = me.conversations.brief(call_id)             # summary, key points, tasks, sentiment, topics, alerts
tasks = me.conversations.open_tasks()
my_team = next(t for t in me.conversations.teams() if t.kind == "team")   # teams first, Management last
board = me.conversations.team_view(my_team)          # for a manager: counts, alerts, open tasks, briefs
```

| Helper | Returns | Limits |
|---|---|---|
| `me()`, `teams()` | Who is signed in and the teams they can see: `kind == "team"` first in name order, Management last. `me().lines` is `None`: the API gives a user login no way to read its own lines | |
| `calls(*, day=None, since=None, until=None, team=None, number=None, search=None, limit=50)` | `list[CallBrief]`, newest first; default today | window at most 31 days, `limit` at most 200 |
| `brief(call_id)` | One `CallBrief` with key points, tasks, topics and the alerts it raised (read from one page of that day's alerts, so a day with more than 100 alerts can miss some) | no transcript, no recording |
| `transcript(call_id)` | The transcript of one call | one call per request |
| `recording_link(call_id)` | A `RecordingLink` that expires; the SDK never downloads the audio | |
| `caller_history(number, *, limit=10)` | Recent briefs for one caller (last 31 days) | `limit` at most 50 |
| `open_tasks(*, due=None, team=None)` | Open tasks with the id of the call each came from | up to 200 |
| `alerts(*, since=None, until=None, team=None, limit=50)` | `list[AlertBrief]` on this person's teams. `status=` raises `InvalidRequestError` and `holder` is `None`: the API has no alert status or holder yet | as `calls` |
| `alert(alert_id)` | One alert with its call brief | |
| `team_view(team, *, day=None, since=None, until=None)` | Counts, alerts, open tasks and briefs for one team | as `calls` |
| `topics(*, since=None, until=None, team=None)` | Topic volumes and rising topics (default last 7 days) | needs Insights Hub access |
| `reference(call_or_alert)` | The id and its page in the app, to pass to another system in place of content | |
| `parse_first_alert_event(payload)` | A `FirstAlertEvent` | |

- **Caller numbers are masked** to their last four digits (`***0142`) unless the client was created with `mask_numbers=False`, also where a number appears in a name. Extensions are shown as they are.
- **Links**: `CallBrief.link`, `AlertBrief.link` and `reference()` give the page in the app, `<app>/after-call-copilot/calls/<id>` or `<app>/first-alert-copilot/alerts/<id>`; they carry only the id.
- `<app>` is `https://app.intelligence.cloud` unless you pass your own address: `Client(app_url="https://...")`.
- **Limits are checked before any request**: a longer window, a larger limit, `number` with `search`, or a date without a time zone raises `InvalidRequestError`. "Today" and `day=` are midnight to midnight in this machine's time zone, daylight saving included.
- **Nothing is logged.** Printing a brief shows its id and time only. Keep summaries, names and numbers out of your own logs too.
- An administrator login raises `WrongLoginError`. There is no helper that walks every call; for a bounded daily job use `client.intelligence.iter_calls`.

## Quick start: conversation intelligence (frontline)

```python
from datetime import datetime, timedelta, timezone
from intelligence_cloud import Client

data = Client(api_key=...)  # the frontline integration user's own key
since = datetime.now(timezone.utc) - timedelta(days=1)

for call in data.intelligence.iter_calls(date_from=since, sentiment="negative"):
    detail = data.intelligence.get_call(call["id"])
    transcript = data.intelligence.get_transcript(call["id"])

for alert in data.intelligence.iter_alerts(alert_name="Upset Customer", date_from=since):
    print(alert["id"], alert["call_id"])
```

- `phone` and `text` both search the one search field (names, numbers, summary and transcript text). Pass one or the other.
- Without `date_from`, calls and alerts start at 00:00 UTC seven days ago.
- Dates accept time-zone-aware `datetime` objects or full RFC 3339 strings and are sent in UTC. A date alone (`2026-11-01`) and a `datetime` without a time zone are refused: use `2026-11-01T00:00:00Z` or `datetime.now(timezone.utc)`.
- `alert_name` is the exact, case-sensitive rule name.
- Calls and alerts as they happen arrive on the After Call and First Alert [webhooks](#webhooks). Don't poll the API for new data: read it when a person asks for something or when a webhook tells you to fetch details, and run scheduled jobs (exports, digests) at most once a day over a bounded date window.

### Recordings

```python
link = data.intelligence.get_recording_url(call_id)
if link:
    audio = httpx.get(link.url)   # WAV; no Authorization header; Range requests work
```

The link is signed and valid for 120 minutes (`link.expires_at`). Anyone with the link can download the audio: treat it as a secret, never log it, and fetch a new one when it expires. Returns `None` when the call has no recording.

## Method list

Every API operation is a method named after its `operationId` in snake case, grouped by reference section. Path ids are positional; filters are keyword arguments; request bodies are a `dict` with the field names from the reference.

- List methods return a `Page` (`items`, `next_cursor`, `has_more`, `total`, `raw`). `items` holds the records with the `type`/`attributes` wrapper removed.
- Each list method has an `iter_*` twin that follows cursors 100 at a time.
- Single reads and writes return the response body as documented (`intelligence_cloud.unwrap(body)` returns the record inside).

| Namespace | Methods |
|---|---|
| `client.resellers` | `get_reseller_branding`, `update_reseller_branding`, `get_reseller_smtp_settings`, `save_reseller_smtp_settings`, `delete_reseller_smtp_settings` |
| `client.companies` | `list_companies` / `iter_companies`, `create_company`, `get_companies_mfa_summary`, `get_company`, `update_company`, `deactivate_company`, `reactivate_company`, `get_company_branding`, `update_company_branding`; helpers `add_products`, `remove_products`, `find_company`, `find_companies` |
| `client.sso` | `list_company_domains`, `claim_company_domain`, `remove_company_domain`, `list_domain_verifications`, `verify_domain`, `get_identity_provider`, `connect_identity_provider`, `disconnect_identity_provider`, `test_identity_provider` |
| `client.products` | `list_products`, `list_company_products`, `list_user_products`, `enable_user_product`, `disable_user_product` |
| `client.locations` | `list_verticals`, `list_company_locations` / `iter_company_locations`, `create_location`, `get_location`, `update_location`, `deactivate_location`, `reactivate_location`; helpers `add_products`, `remove_products`, `find_location` |
| `client.groups` | `list_user_groups` / `iter_user_groups`, `create_user_group`, `get_user_group`, `update_user_group`, `delete_user_group`, `get_user_group_membership`, `set_user_group_membership`; helpers `add_members`, `remove_members`, `add_user_to_groups`, `remove_user_from_groups`, `user_group_ids`, `find_group` |
| `client.connectors` | `list_connector_types`, `test_connector`, `list_location_connectors` / `iter_location_connectors`, `create_connector`, `get_connector`, `update_connector`, `deactivate_connector`, `reactivate_connector`, `list_company_connectors` / `iter_company_connectors`; helpers `wait_for_status`, `find_connector` |
| `client.first_alert` | `list_alert_rules` / `iter_alert_rules`, `create_alert_rule`, `get_alert_rule`, `update_alert_rule`, `delete_alert_rule`, `duplicate_alert_rule`, `get_first_alert_config`, `save_first_alert_config` (its `webhook_url` field deprecated), `test_first_alert_webhook` (deprecated), `get_alert_notification_preferences`, `set_alert_email_preferences`, `set_alert_digest_preferences`; helpers `add_monitored_numbers`, `remove_monitored_numbers`, `set_monitored_numbers`, `add_rule_groups`, `remove_rule_groups`, `find_rule` |
| `client.insights_hub` | `get_insights_hub_setup`, `save_insights_hub_setup`, `update_insights_hub_setup`, `get_insights_hub_config`, `update_insights_hub_config`, `get_user_insights_hub_access`; helpers `add_numbers`, `remove_numbers`, `set_numbers`, `add_groups`, `remove_groups` |
| `client.users` | `list_company_users` / `iter_company_users`, `create_company_user`, `get_company_user`, `update_company_user`, `deactivate_company_user`, `reactivate_company_user`, `resend_invitation`, `reset_password`, `get_user_number_mappings`, `set_user_number_mappings`, `list_location_users` / `iter_location_users`, `get_location_user`; helpers `find_user_by_email`, `add_locations`, `remove_locations`, `user_numbers`, `add_numbers`, `remove_numbers`, `set_numbers` |
| `client.after_call_settings` | `get_user_after_call_settings`, `update_user_after_call_settings` |
| `client.account` | `get_me`, `list_visible_locations` / `iter_visible_locations` |
| `client.calls` | `list_calls` / `iter_calls`, `get_call`, `get_call_transcript` |
| `client.alerts` | `list_alerts` / `iter_alerts`, `get_alerts_dashboard` |
| `client.tasks` | `list_tasks` / `iter_tasks` |
| `client.insights` | `get_insights_dashboard`, `list_topic_calls` / `iter_topic_calls` |
| `client.webhooks` | `list_location_webhooks`, `create_location_webhook`, `list_user_webhooks`, `create_user_webhook`, `list_my_webhooks`, `create_my_webhook`, `get_webhook`, `update_webhook`, `delete_webhook`, `list_webhook_signing_secrets`, `create_webhook_signing_secret`, `get_webhook_signing_secret`, `test_webhook`, `list_webhook_deliveries` / `iter_webhook_deliveries`, `get_webhook_delivery`, `resend_webhook_delivery`; deprecated: `get_after_call_webhook`, `save_after_call_webhook`, `test_after_call_webhook` |
| `client.intelligence` | `whoami`, `require_frontline`, `search_calls` / `iter_calls`, `get_call`, `get_transcript`, `get_recording_url`, `search_alerts` / `iter_alerts`, `get_alert(alert_id, with_call=False)`, `get_alerts_dashboard`, `list_tasks` / `iter_tasks`, `get_insights_dashboard`, `list_topic_calls` / `iter_topic_calls`, `get_after_call_webhook`, `set_after_call_webhook`, `test_after_call_webhook`, `get_first_alert_webhook`, `set_first_alert_webhook`, `test_first_alert_webhook` (these six deprecated) |
| `client.accounts` | see "Account layer" |
| `client.conversations` | see "Conversation layer" |
| `client` | `login`, `logout`, `close` |

Module level: `verify_webhook`, `parse_after_call_event`, `parse_first_alert_event` (with `FirstAlertRule` and `EventRecipient`), `UnknownEvent`, `MAX_EVENT_BYTES`, `mask_number`, `Deduplicator`, `FileTokenStore`, `unwrap`, `Page`, the error classes and the spec dataclasses.

### Rules the SDK applies for you

- **Filters:** list methods accept only the filters the API supports. The API ignores unknown parameters silently, so the SDK refuses them before sending (`TypeError` for an unknown keyword, `InvalidRequestError` for a bad value). Enums are checked; `numbers` takes up to 25 entries and strips `+`, `-`, spaces and brackets, and sends a North American number as its last 10 digits (`+1 555-555-0142` becomes `5555550142`, which also matches records stored without the 1); `location_id` lists take up to 50 ids.
- **Full-replacement writes** (group members, a user's groups, number mappings, First Alert monitored numbers, Insights Hub numbers and groups, company and location products, rule groups) have `add_*` / `remove_*` helpers that read, merge and write. The First Alert helpers always resend the webhook URL so it is not cleared.
- **User create** always sends an `Idempotency-Key` (reused on retries). If the create returns 422 but left the user behind, the SDK finds the user by email and applies `location_ids`.
- **Connectors:** `create_connector`, `reactivate_connector` and `deactivate_connector` wait for the final status, checking every 10 seconds for up to 10 minutes (`timeout=` in seconds; `wait=False` to return at once). An `error` raises `ConnectorError` with `state_reason`; no final status in time raises `ConnectorTimeoutError`.
- **Responses** carry only the fields in the published reference. Anything else is dropped. With `Client(keep_unknown_fields=True)` new fields the reference does not list yet are kept on the customer-lifecycle (admin) reads; `get_me`, sign-in and every conversation-data read (calls, transcripts, alerts, tasks, insights) always keep only the documented fields. Either way, the one-time sign-in link a user create can return is never passed through or logged.
- **Test endpoints** (connector dry run, webhook tests) report only success and the HTTP status.
- **Retries:** see "Retries" below.
- **Path arguments:** every value placed in a URL path (ids) must be the whole value, 1 to 128 Unicode code points, not `.` or `..`, with no `/`, `\`, `?`, `#`, `%`, control character (U+0000–U+001F, U+007F–U+009F) or whitespace (including U+00A0, U+2028, U+2029, U+3000 and U+FEFF); nothing is trimmed first, so `" a"` is refused. Anything else raises `InvalidRequestError` before any request. What remains is percent-encoded.
- **Body types:** the JSON type of every top-level body field is checked against the spec before sending (a boolean must be `true`/`false`, a number a number). Allowed values are not checked: the platform decides them and adds new ones (a connector type it does not have is refused by the platform).
- **Free text:** search terms, numbers and alert names must be real strings, trimmed, at most 200 characters (search terms at least 2).
- **Checks first:** every helper of both layers checks its arguments before it signs in or sends anything. Bad input raises `InvalidRequestError` with no request made, so it costs no sign-in (sign-in is limited to 5 a minute).

### Retries

One policy, the same in every SDK:

| Situation | What the client does |
|---|---|
| Network failure (no connection, timeout) or 5xx on a read, update, delete, user create or signing-secret create (each carries an idempotency key, reused on every try) | Retries up to `max_retries` (3) times with exponential backoff and jitter: about 0.5, 1 and 2 seconds plus up to half again |
| Sign-in | Retried after a failure that provably never left (no connection made, no free pooled connection, a request that could not be written), after a 5xx, and after a 429 within the wait limit. **Not** retried after a timeout or reset once the request was sent |
| Token renewal | The refresh token is sent again **only** after a 429 (the server did not use it) or after a network failure that provably never left this machine (no connection made, no free connection in the pool, a request that could not be written). Any other outcome (a 5xx, a timeout after the request left, an unreadable answer) may have used it: it is never resent, and the client signs in instead. Sending a used refresh token ends every session of that login |
| Network failure or 5xx on any other create | Not retried: the error is raised, so nothing is created twice |
| 429 with `Retry-After` within the limit (60 s; for sign-in, `login_rate_limit_wait`, default 60 s) | Waits `Retry-After` (backoff when absent), then retries; sign-in waits once. `Retry-After` counts only as decimal seconds (`[0-9]+(.[0-9]+)?`, at most 9 digits before the point); an HTTP date, `INF`, `NaN`, `1e2`, a negative or empty value is treated as absent (backoff applies). `RateLimitError.retry_after` is a float or None |
| 429 with `Retry-After` above the limit | Raises `RateLimitError` at once with `.retry_after` set; it never waits first and then fails |
| 401 on a request | Renews the token once and retries |

**Bounds.** One API request, including the sign-in or token renewal it needs and every retry and wait, never runs past **`deadline`** (default **120 seconds**). When the time left cannot cover the next wait, the client stops at once: `RateLimitError` (with `.retry_after`) after a 429, `NetworkError` with `kind` `"timeout"` after network failures, or the last 5xx as an `ApiError`. Each attempt gets at most `timeout` (30 s) or the time left, whichever is less, split across httpx's phases (connect 20%, write 20%, read 50%, pool 10%); a response that keeps sending bytes slowly can still outlast `timeout`, because httpx times the gap between reads, not the whole read, but never the deadline beyond one such gap. Helpers that make many requests (`create_customer`) apply the deadline to each request. Connector settle waits are not counted: they have their own `timeout` (600 s). Inside a web request, pass a smaller `deadline` (for example 10), `login_rate_limit_wait=0` and `max_retries=1`.

## Error handling

```python
from intelligence_cloud import ApiError, NotFoundError, ConflictError, ValidationError

try:
    admin.companies.get_company(company_id)
except NotFoundError:
    ...  # also returned for records outside this login's scope
except ApiError as e:
    log.warning("Intelligence Cloud error %s %s request_id=%s", e.status, e.code, e.request_id)
```

Log `status`, `code` and `request_id`, not exception text or response bodies. `str(error)` carries only the status, code and request id, plus text the SDK wrote itself (such as "Extension is already monitored at another location."). The server's own text is on `e.server_message` (also `e.message`): it can echo numbers or names from the request, so keep it out of logs.

The error tree is the same in every SDK language:

```
IntelligenceCloudError
├─ ApiError (status, code, server_message, request_id, public_message; .message = server_message)
│   ├─ AuthError (401: sign-in failed, the token could not be renewed, or the API key cannot be used: code API_KEY_INVALID)
│   │   ├─ MfaRequiredError (the integration user's company has MFA on)
│   │   └─ PasswordExpiredError
│   ├─ ApiKeyNotAllowedError (403 API_KEY_NOT_ALLOWED: no API key may make this request; .operation)
│   ├─ NotFoundError (404: not found, or outside what this login can see)
│   ├─ ConflictError (409: duplicate, already active or inactive, extension held elsewhere; .extensions)
│   ├─ ValidationError (400, 422)
│   ├─ RateLimitError (429; .retry_after)
│   └─ NetworkError (status 0; .kind transport | timeout | decoding; the HTTP library's error is not attached)
├─ InvalidRequestError (bad input, refused before sending; also a ValueError)
├─ WrongLoginError (the other kind of login is needed; the message says which)
│   └─ FrontlineRequiredError (client.intelligence asked for conversation data with an admin login)
├─ ConnectorError (a connector ended in error; .state_reason)
│   └─ ConnectorTimeoutError (a new connector did not settle in time)
├─ ExtensionMappingError (numbers not mapped; .user_id, .cause)
├─ AccountError (an account helper stopped part-way; .step, .result, .cause, .find(type))
├─ WebhookPayloadError (a webhook body is not JSON or is malformed: answer 400; also a ValueError)
│   └─ PayloadTooLargeError (over max_bytes, 256 KB: answer 413)
└─ WebhookSignatureError (verify_webhook refused the request: answer 401; .reason)
```

All derive from `IntelligenceCloudError`.

## Webhooks

Webhooks are how your integration hears about new calls and alerts: the After Call webhook for every call, the First Alert webhook for each alert as it fires. Subscribe to them; don't poll the API for new data.

### Configure (admin)

A webhook belongs to a location, or to a person (a personal webhook, below), and names the events it carries: `end_of_call_summary` (the After Call event) and `first_alert_triggered` (the First Alert event). Every request it sends is signed with its **signing secret** (Standard Webhooks), and every delivery is logged and can be resent.

```python
hook = unwrap(admin.webhooks.create_location_webhook(location_id, {
    "url": "https://hooks.example.com/ic/after-call",
    "events": ["end_of_call_summary"],
    "receiver_drops_duplicates": True,          # only if your receiver drops a webhook-id it has already processed
}))
store_secret(hook["id"], hook["signing_secret"])  # whsec_...: returned in full only here; put it in your secret store

admin.webhooks.update_webhook(hook["id"], {"enabled": False})       # pause; delete_webhook removes it
unwrap(admin.webhooks.test_webhook(hook["id"]))                     # {"status": "delivered" | "failed", "http_status", "duration_ms", "error_class"}

# A new secret: the old one keeps signing for 24 hours (two signatures per request), then stops.
new = unwrap(admin.webhooks.create_webhook_signing_secret(hook["id"]))   # new["signing_secret"], new["previous"]["expires_at"]
admin.webhooks.list_webhook_signing_secrets(hook["id"])             # last 4 characters only
admin.webhooks.get_webhook_signing_secret(hook["id"], secret_id)    # view a value again (audited, limited per hour)

# The delivery log, newest first, and resending a failed delivery (same webhook-id, same body).
for d in admin.webhooks.iter_webhook_deliveries(hook["id"], status="failed"):
    if not d["body_cleared"]:                                       # bodies are kept 30 days
        admin.webhooks.resend_webhook_delivery(hook["id"], d["id"])
admin.webhooks.get_webhook_delivery(hook["id"], delivery_id)        # the delivery and its attempts

# The First Alert location webhook: every alert at the location whose call involves a monitored number.
alerts = unwrap(admin.webhooks.create_location_webhook(location_id, {
    "url": f"https://hooks.example.com/ic/alerts/{alert_path_token}",
    "events": ["first_alert_triggered"],
}))
```

- One webhook per event at a location: a second `end_of_call_summary` webhook raises `ConflictError`. It receives **every call at the location**. URLs are HTTPS only; private and loopback addresses are refused (`ValidationError`). `first_alert_triggered` is refused (`ValidationError`, code `EVENT_NOT_SUPPORTED`) until your platform has First Alert on these routes; until then keep using the First Alert configuration methods below. A First Alert location webhook needs the `alert_rules:read` scope to read and `alert_rules:update` to change.
- The key (or login) needs the `calls:write` scope: reseller admins, customer admins, and location admins for their own locations. Frontline and reseller support logins get 403, and a location or webhook outside your login's reach is `NotFoundError`.
- Replies that carry a webhook address or a signing secret are dicts that print with both hidden (`https://hooks.example.com/***`, `***`): read them by key, never log them.
- Limits per webhook: 5 new secrets and 20 secret views an hour, one test send every 10 seconds, 30 resends an hour (`RateLimitError`, with `retry_after` on resends). `test_webhook` raises `ApiError` 503 `SIGNING_UNAVAILABLE` when the webhook cannot be signed: nothing is sent unsigned.
- `create_location_webhook`, `test_webhook` and `resend_webhook_delivery` are never repeated after a 5xx or a lost answer (reads, updates and deletes are, as described under "Retries"); read the webhook or the delivery log before you try again.
- `create_webhook_signing_secret` sends an `Idempotency-Key` (pass `idempotency_key=` to choose it: non-blank ASCII without control characters, or `InvalidRequestError` before anything is sent) and is retried like user create. If an earlier try already made the secret and only its answer was lost, the API answers `409 SECRET_ALREADY_CREATED` with the secret's address; the SDK then reads that secret (an audited view) and returns it, without `previous`. Any other 409 is raised as `ConflictError`, whose `.location` holds the `Location` header when there is one.
- Retries: a failed delivery is tried again on the Standard Webhooks schedule for at least 24 hours (8 to 10 attempts), honouring `Retry-After`. A 3xx (redirects are never followed) and 4xx answers other than 408, 425 and 429 are final. A request that was sent but got no answer is repeated only when `receiver_drops_duplicates` is on.
- The routes answer `NotFoundError` until your platform has them on: until then keep using the After Call methods below.
- Monitored numbers stay on the First Alert configuration (`client.first_alert.add_monitored_numbers` and the other helpers). Its `webhook_url` field is deprecated: the same address is the location webhook carrying `first_alert_triggered`, and either route shows a change made through the other.

#### Personal webhooks

A frontline user can have their own First Alert and After Call webhooks (`owner.type` `user`). A personal First Alert webhook receives the alerts that user would get by email (a rule of one of their groups fired on a call they were on); a personal After Call webhook receives the calls the user can see. The user's email settings do not apply: the webhook's own `enabled` decides. The same webhook model, secrets, test sends and delivery log as a location webhook.

```python
# An admin, for a person at one of their locations (calls:read / calls:write, and first-alert:read /
# first-alert:write for first_alert_triggered). An API key may call these.
hooks = unwrap(admin.webhooks.list_user_webhooks(location_id, user_id))
hook = unwrap(admin.webhooks.create_user_webhook(location_id, user_id, {
    "url": "https://hooks.example.com/ic/people/7f3c...",
    "events": ["first_alert_triggered"],
}))
store_secret(hook["id"], hook["signing_secret"])

# The person themself, signed in: /me/webhooks.
mine = unwrap(person.webhooks.list_my_webhooks())
person.webhooks.create_my_webhook({"url": "https://hooks.example.com/ic/me", "events": ["end_of_call_summary"]})
```

- **Frontline users only.** Creating a personal webhook for a person whose role is not `frontline_user`, or switching one on with `update_webhook(webhook_id, {"enabled": True})`, raises `ValidationError` with `code == "WEBHOOK_OWNER_NOT_ELIGIBLE"` (422). Reading, switching off and deleting stay allowed, so a webhook kept after its person's role changed can be removed; it receives nothing.
- **`list_my_webhooks` and `create_my_webhook` need a signed-in person**, not an API key: a key is not a person. With an API key the client raises `ApiKeyNotAllowedError` before sending anything (the platform answers 403 `API_KEY_NOT_ALLOWED` the same way). The only sign-in this SDK has besides a key is the deprecated email and password, retired on 31 March 2027: a person normally manages their own webhooks in the web app. A frontline user's own key reads their conversation data but cannot manage their webhooks through these two; an admin's key manages them with `list_user_webhooks` and `create_user_webhook`.
- One webhook per event per person (`ConflictError`). The same URL saved for both events is two webhooks. Manage each one afterwards with `get_webhook`, `update_webhook`, `delete_webhook`, the signing-secret methods, `test_webhook` and the delivery log; a frontline user may call those on their own personal webhooks.
- For a company whose email content policy is restricted, a personal webhook receives the restricted body (`content == "restricted"`, see "Receive First Alert"). A location webhook always receives the full body.
- The routes answer `NotFoundError` until your platform has them on.

**Deprecated: the After Call automation methods.** `client.webhooks.get_after_call_webhook`, `save_after_call_webhook` and `test_after_call_webhook`, and `client.intelligence.get_after_call_webhook`, `set_after_call_webhook` and `test_after_call_webhook`, still work and read and write the same webhook as the new routes, but each call issues a `DeprecationWarning`. The platform removes their routes no sooner than **5 April 2027** (its replies carry `Deprecation` and `Sunset` headers); a major SDK version removes the methods then.

| Deprecated | Use |
|---|---|
| `get_after_call_webhook(location_id)` | `list_location_webhooks(location_id)`, then `get_webhook(webhook_id)` |
| `save_after_call_webhook(location_id, {"webhook_url", "enabled"})`, `set_after_call_webhook(location_id, url, enabled)` | `create_location_webhook(location_id, {"url", "events": ["end_of_call_summary"], "enabled"})`, or `update_webhook(webhook_id, {"url", "enabled"})` |
| `test_after_call_webhook(location_id)` | `test_webhook(webhook_id)` (its reply is `status`, `http_status`, `duration_ms`, `error_class`) |

**Deprecated: the First Alert configuration's webhook methods.** `client.intelligence.get_first_alert_webhook`, `set_first_alert_webhook` and `test_first_alert_webhook`, and `client.first_alert.test_first_alert_webhook` (the `test-webhook` route), still work and read and write the same address as the webhook routes, but each call issues a `DeprecationWarning`. The `webhook_url` field of `get_first_alert_config` / `save_first_alert_config` is deprecated too; those methods stay for the monitored numbers. They are removed no sooner than 90 days after the notice, in a new major SDK version.

| Deprecated | Use |
|---|---|
| `get_first_alert_webhook(location_id)` | `list_location_webhooks(location_id)`: the webhook whose `events` include `first_alert_triggered` |
| `set_first_alert_webhook(location_id, url)` | `create_location_webhook(location_id, {"url", "events": ["first_alert_triggered"]})`, `update_webhook(webhook_id, {"url"})`, or `delete_webhook(webhook_id)` to clear it |
| `test_first_alert_webhook(location_id)`, `first_alert.test_first_alert_webhook(location_id, {"url"})` | `test_webhook(webhook_id)`: it sends the real event's shape, signed |

`accounts.offboard_customer` still pauses the After Call webhook and clears the First Alert address through the old routes, without a warning, so it works on every platform until the removal.

### Verify the signature

Every request carries `webhook-id`, `webhook-timestamp` (Unix seconds, of this attempt) and `webhook-signature` (`v1,<base64>`, two of them separated by a space for 24 hours after a new secret). Check them on the **raw body**, before parsing it:

```python
from intelligence_cloud import WebhookSignatureError, verify_webhook

try:
    webhook_id = verify_webhook(raw_body, request.headers, os.environ["IC_WEBHOOK_SECRET"])
except WebhookSignatureError as err:
    return 401                                   # log err.reason only, never the headers or body
if already_processed(webhook_id):                # the same on every retry and resend of one event
    return 204
```

- `verify_webhook(body, headers, secret, *, tolerance=300, now=None)` returns the `webhook-id`. `body` is bytes as received (a `str` is encoded as UTF-8; parsed JSON is refused). `headers` is any mapping (any case) or a list of `(name, value)` pairs, as `str` or `bytes` (an ASGI scope's raw headers). `secret` is the `whsec_...` secret (the prefix is optional) or a list of secrets, for example the old and the new one while you switch.
- It accepts the request when any `v1` signature matches with any secret, compared in constant time. It refuses a timestamp more than `tolerance` seconds (default 300, at least 1) from your clock in either direction.
- `WebhookSignatureError.reason` is `missing_headers`, `invalid_timestamp`, `timestamp_too_old`, `timestamp_too_new` or `no_matching_signature`: answer 401. A secret that is not `whsec_` + base64, an empty list, a parsed body or a tolerance under 1 second is your mistake: `InvalidRequestError`. No error text contains a secret, a signature or the body.
- It is the public Standard Webhooks scheme: any Standard Webhooks library verifies the same requests.
- In tests, `intelligence_cloud.testing.sign_webhook(body, secret, webhook_id=None, timestamp=None)` returns the three headers the platform would send.
- Turn the check on once your provider has signing on: until then requests carry no signature and would fail with `missing_headers`. The body, `Content-Type` and `User-Agent` stay as they are.

### Receive

- Check the signature first (above). Until signing is on for your platform, and as a second check afterwards, use HTTPS and put a token of at least 32 random characters in the path, one per location, read from your secret store: `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Compare it in constant time (`hmac.compare_digest` on bytes). Treat the URL as a secret and keep it out of proxy, load balancer and APM logs.
- Answer 2xx within 2 seconds and do the work afterwards. Redirects count as failures. Delivery is retried for at least 24 hours once your platform has the delivery queue on (before that: 3 tries, then dropped); a delivery keeps its `webhook-id` on every retry and resend.
- `parse_after_call_event` refuses bodies over 256 KB (`PayloadTooLargeError`: answer 413) and returns `UnknownEvent` for event types it doesn't handle: answer 2xx and ignore them. It refuses an event (`WebhookPayloadError`: answer 400) exactly when a field the published schema marks required is missing or has the wrong JSON type (`version`, `type`, `is_test`, `location_id`, `timestamp`, `call` with `id`, `call_type`, `duration_seconds`, `call_date`, and `location`); other fields may be absent and read as None when they have the wrong type; unknown fields are dropped; an integer is a whole-number JSON number. `call_date` and `timestamp` read as None when their text is not a date. Answer 404 for a wrong token.
- A personal After Call webhook's event is the location event plus `event.recipient` (an `EventRecipient` with `user_id`); a location webhook's event has `recipient` None. For a company whose email content policy is restricted, a personal webhook's event has `event.content == "restricted"` (`event.restricted` is True): no caller or callee names or numbers and no summary. Otherwise `content` is `"full"`.
- Treat an event as a notification. Before you write anything from it into another system, read the call with `get_call(event.call.id)` using your frontline integration user; a `NotFoundError` means drop the event.
- **Store by call id and upsert.** The same call can arrive again (retries, calls with several legs), and **a later delivery can carry newer data**: it replaces the earlier one. Store each delivery durably under `upsert_key(event)` (the call id) before acknowledging. Never drop a delivery because its call id was seen before.
- **Check, compare, store, remember.** `Deduplicator.seen(event)` only checks whether this exact delivery was remembered; `remember(event)` records it and is called **after** your durable write. In order: parse → if `seen(event)`: answer 2xx → load what is stored under `upsert_key(event)` → if `is_older(event, stored)`: `remember(event)` and answer 2xx without storing → else upsert → `remember(event)` → answer 2xx. If the write fails, answer 5xx and do not remember: the sender's retry is then processed. `is_older` compares the events' own `timestamp` fields (false when either has none). **Ordering relies on the event's timestamp; when two deliveries carry the same timestamp, the later arrival wins.** Without the comparison, a v1 that failed to store and is retried after v2 was stored would overwrite newer data with older. An exact re-delivery is the same event type, location and call id with the same content: the SHA-256 of the **RFC 8785 (JSON Canonicalization Scheme)** form of the event as the SDK reads it (numbers as doubles, keys in UTF-16 order), because the payload carries no version marker. A later delivery with newer data is not seen. Bodies that are not I-JSON (duplicate keys, NaN, a lone surrogate) are refused with `WebhookPayloadError`. Two things follow: two identical deliveries arriving at the same moment can both be "not seen" (harmless, because storing is an upsert by call id); and a delivery that differs only in a field the SDK does not document counts as a re-delivery, because the event is read through the published schema before hashing. It takes an event, a parsed body or the raw bytes; a plain id is refused, because an id alone cannot tell newer data apart.
- Its default store is **in memory and per process**: with more than one worker or process it misses deliveries the others remembered. Pass a shared store with `has(key)` and `add(key)`, for example `Deduplicator(store=SharedStore(kv))` over a key-value store your workers share, where `has` is `return bool(kv.exists("ic:" + key))` and `add` is `kv.set("ic:" + key, 1, ex=86400)`; `kv` is your own client.
- To test locally, post the sample event: `curl -X POST http://localhost:8080/ic/after-call/$IC_WEBHOOK_TOKEN -H 'Content-Type: application/json' -d @examples/after-call-sample.json`, or run `python examples/webhook_receiver.py --self-test` (from the source distribution).

FastAPI:

```python
import hmac
import os

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from intelligence_cloud import (AfterCallEvent, Deduplicator, PayloadTooLargeError, WebhookPayloadError,
                                is_older, parse_after_call_event, upsert_key)

app = FastAPI()
dedup = Deduplicator()
PATH_TOKEN = os.environ["IC_WEBHOOK_TOKEN"]  # from your secret store
if len(PATH_TOKEN) < 32:
    raise SystemExit("IC_WEBHOOK_TOKEN must be at least 32 characters")

@app.post("/ic/after-call/{token}")
async def after_call(token: str, request: Request, background: BackgroundTasks):
    if not hmac.compare_digest(token.encode(), PATH_TOKEN.encode()):
        raise HTTPException(status_code=404)
    try:
        event = parse_after_call_event(await request.body())
    except PayloadTooLargeError:
        raise HTTPException(status_code=413)
    except WebhookPayloadError:
        raise HTTPException(status_code=400)
    if not isinstance(event, AfterCallEvent) or event.is_test or dedup.seen(event):
        return {"ok": True}                          # other types, tests and exact re-deliveries
    try:
        stored = store.get(upsert_key(event))        # what you stored for this call, or None
        if stored is not None and is_older(event, stored["timestamp"]):
            dedup.remember(event)                    # an older delivery arriving late: keep the newer data
            return {"ok": True}
        store.upsert(upsert_key(event), event.raw)   # durable, keyed on the call id: newer data replaces older
    except StorageError:
        raise HTTPException(status_code=503)         # not remembered: the sender's retry is processed
    dedup.remember(event)                            # only after the write
    background.add_task(handle, upsert_key(event))   # read the call with get_call, then upsert your copy
    return {"ok": True}
```

Flask:

```python
import hmac

from flask import Flask, abort, request
from intelligence_cloud import AfterCallEvent, PayloadTooLargeError, WebhookPayloadError, parse_after_call_event

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 262_144

@app.post("/ic/after-call/<token>")
def after_call(token):
    if not hmac.compare_digest(token.encode(), PATH_TOKEN.encode()):
        abort(404)
    try:
        event = parse_after_call_event(request.get_data())
    except PayloadTooLargeError:
        abort(413)
    except WebhookPayloadError:
        abort(400)
    if isinstance(event, AfterCallEvent) and not event.is_test:
        durable_queue.upsert(event.call.id)   # a persistent queue keyed on call.id: a later delivery re-opens it
    return {"ok": True}
```

`seen` and `remember` have the same names and meaning in all three SDKs. The in-memory store keeps the last 10,000 delivery keys.

### Receive First Alert

The First Alert webhook posts the alert that fired (`type` `first_alert_triggered`): the alert, every rule that fired, the location, the call and the time. `parse_first_alert_event` returns a `FirstAlertEvent`:

- `alert_id` (letters, digits, `-` and `_`, at most 128 characters, under `alert_id`, else `alert.id`, else `id`; the first present decides, and anything else is refused), and `rule` (the highest-priority rule's name, `alert.rule_name`), `location_id`, `call_id` and `timestamp` when the delivery carries them; `raw` holds the whole payload. Bodies in the shape sent before First Alert moved onto the webhook routes parse as they always did.
- `rules`: a list of `FirstAlertRule` (`id`, `name`, `priority`: `critical`, `high`, `medium` or `low`, and `matched`, the conditions that matched, for example `Sentiment < -40`), highest priority first. Empty when the body has none.
- `recipient`: an `EventRecipient` (`user_id`) on a personal webhook's event; None on a location webhook's.
- `content`: `"restricted"` for a personal webhook of a company whose email content policy is restricted, else `"full"` (`event.restricted` is the same as a boolean). A restricted body keeps the alert (id, status, time, link, rule names and priorities) and the call's id, direction, duration and start time, and leaves out names, numbers, matched conditions, sentiment, summary, keywords and topics. Read the alert and call with the API if you need more.
- Printing the event shows only the alert id and time.

Take the alert id, answer 2xx at once, then fetch the alert and its call with a login in every alert group:

```python
@app.post("/ic/alerts/{token}")
async def first_alert(token: str, request: Request, background: BackgroundTasks):
    if not hmac.compare_digest(token.encode(), ALERT_TOKEN.encode()):   # IC_ALERT_WEBHOOK_TOKEN, 32+ characters
        raise HTTPException(status_code=404)
    try:
        event = parse_first_alert_event(await request.body())
    except PayloadTooLargeError:
        raise HTTPException(status_code=413)
    except WebhookPayloadError:
        raise HTTPException(status_code=400)
    if not alert_dedup.seen(event):
        alert_queue.put(event.alert_id)                 # durable
        alert_dedup.remember(event)                     # after the write
        background.add_task(handle_alert, event.alert_id)
    return {"ok": True}

def handle_alert(alert_id: str):
    alert = data.intelligence.get_alert(alert_id, with_call=True)   # None when this login can't see it
    if alert:
        page_on_call_manager(alert["id"], alert["call_id"])          # ids only; never log the summary
```

If your receiver was unavailable, read the window you missed once and skip alerts you have already handled:

```python
for alert in data.intelligence.iter_alerts(date_from=went_down - timedelta(minutes=30), date_to=came_back):
    if alert["id"] not in handled:                     # your own store of handled alert ids
        handle_alert(alert["id"])
        handled.add(alert["id"])
```

Alerts are dated by their call, so start the window 30 minutes before the receiver went down.

## Testing your code

`intelligence_cloud.testing` is a supported fake API: run your code and CI with no account and no network. `FakeAPI.client(role="admin" | "user", **client_options)` returns a real `Client` wired to it; `FakeAPI.client(api_key=FAKE_API_KEY)` returns one that sends a key and acts as the reseller admin; `FakeAPI.client(role="user", as_user=..., api_key=api.new_api_key())` returns one that sends that person's own key and reads their conversation data. One key belongs to one login (a person may own several keys): use `new_api_key()` for each new one. A key client needs `role="user"` for `as_user`, even when that is the fake's default role. The fake refuses to a key what the platform refuses (`403 API_KEY_NOT_ALLOWED`: sign-in, the MFA settings, the product and connector-type lists) and answers `FAKE_REVOKED_API_KEY` with `401 API_KEY_INVALID`.

```python
import pytest
from intelligence_cloud import AccountError, PersonSpec, ValidationError
from intelligence_cloud.testing import FakeAPI


def test_adds_a_base_user():
    api = FakeAPI()
    seeded = api.seed_customer()                         # "Riverbend Auto Group": fictional data
    admin = api.client(role="admin")
    member = admin.accounts.add_base_user(seeded.customer, PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"),
                                          team=seeded.customer.teams[0], line="2109")
    assert member.license == "base_user"
    assert ("POST", f"/companies/{seeded.company_id}/users") in api.writes


def test_reads_todays_calls():
    api = FakeAPI()
    api.seed_customer()
    ids = api.seed_calls(3)
    dana = api.client(role="user", as_user="dana.cho@example.com", api_key=api.new_api_key())  # her own key
    briefs = dana.conversations.calls()                  # a Base Manager: her teams' calls
    assert [b.id for b in briefs] == ids and briefs[0].caller_number.startswith("***")


def test_resumes_after_a_stop():
    api = FakeAPI()
    seeded = api.seed_customer()
    admin = api.client(role="admin")
    person = PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz")
    api.fail_write(2)                                    # the second write of the next call fails
    with pytest.raises(AccountError) as err:
        admin.accounts.add_base_user(seeded.customer, person, team=seeded.customer.teams[0], line="2109")
    assert err.value.find(ValidationError)
    again = admin.accounts.add_base_user(seeded.customer, person, team=seeded.customer.teams[0], line="2109")
    assert again.user_id == err.value.result.user_id     # running it again continues
```

| `FakeAPI` | Does |
|---|---|
| `FakeAPI(*, connector_outcome="active", role="admin", strict=True)` | A new, empty fake |
| `client(role=None, *, as_user=None, api_key=None, **client_options)` | A real `Client` (role "admin" or "user"); waits do not sleep. `as_user` (role "user"): the id or email of a seeded person, so their calls, alerts, tasks and Insights Hub access follow their license and teams; clients for the same person share that login's sessions. `api_key`: the client sends this key instead of signing in, and the key acts as that client's person: the reseller admin, or with `role="user"` the frontline user (`as_user`, or a generic one). A key client needs `role="user"` for `as_user`. Giving one key for another login raises `InvalidRequestError`; deactivating a person or their company revokes their keys for good (`401 API_KEY_INVALID`), and reactivating does not bring them back |
| `new_api_key()` | A new fictional key that passes the client's check, different every time. One key belongs to one login |
| `seed_customer(*, teams=1, people=True)` | Riverbend Auto Group through the account layer: teams, Management, two Base Users per team, one manager. Returns `SeededCustomer` (`customer`, `company_id`, `base_users`, `managers`, `people`: `SeededPerson(user_id, email, license, teams, lines)`) |
| `seed_calls(n=3, *, location_id=None, day=None, alerts=True, tasks=True, recording=False, topics=False)` | Fictional calls with details, tasks and alerts (555-01xx numbers), each reaching a seeded Base User's line in turn. `recording=True` adds a recording link (example.com, expires in two hours); `topics=True` fills topic volumes and rising topics. Returns the call ids, newest first |
| `connector_outcome` | `"active"`, `"connected"`, `"error"` or `"stuck"` (never settles) for connection attempts made after it is set (a connector created or restarted later); it does not change connectors already waiting |
| `settle_connector(connector_id_or_location, outcome="active")` | Settle connectors that are waiting: the one with this id, or every waiting one at this location ("active", "connected" or "error") |
| `fail_next(status=None, *, network=None, sign_in=None, method=None, path=None, retry_after=None, after_processing=False)` | The next matching request fails once: an HTTP status; `network="connect"` (never left), `"read_timeout"`, `"write_timeout"` or `"undecodable"`; or the next sign-in answers `sign_in="mfa_required"`, `"password_expired"` or `"invalid_credentials"`. By default the failure comes before the platform acts (a renewal's token stays unused); `after_processing=True` applies the request first (a write lands, a refresh token is rotated) and loses the answer |
| `fail_write(nth=1, status=400)`, `network_down(down=True)`, `rate_limit(count=1, retry_after=1)`, `expire_access_tokens()` | Simpler knobs: the nth write fails; no network; 429s; every access token expires (the next call renews) |
| `requests`, `writes`, `writes_since(start)`, `count(method, path_regex)`, `reset_log()`, `auth_log` | The request log: **every** request the fake received, including those a knob answered, each with `answer` (the HTTP status, or `"network:connect"` and the like), so retries can be counted. Sign-in and renewal attempts are in `auth_log` ("login", "refresh", and "refresh_reused" when a used refresh token was sent again, which ends every session of that login, as on the platform) |
| `products(uid, lid)`, `numbers(uid, connector_id=None)`, `fa_numbers(lid)`, `ih_numbers(lid)`, `group_members(lid, name)` | State to assert on |

`sign_webhook(body, secret, *, webhook_id=None, timestamp=None)` (module level in `intelligence_cloud.testing`) returns signed Standard Webhooks headers for testing a receiver. The fake does not serve the webhook routes yet; test code that calls them with an `httpx.MockTransport`.

That table is the whole supported surface; anything else on `FakeAPI` starts with an underscore and may change. `client(transport=...)` is refused. The request log masks secret-named values and shows URL fields (`url`, `webhook_url`, any `*_url`) with their path hidden (`https://hooks.example.com/***`), as the SDK does in its own printed forms and tracebacks.

**Strict mode** (`strict=True`) answers with the API's error shape when a request is not what the published spec defines: an unknown path or method (404); an unknown query parameter, or a query value of the wrong type, outside its enum or range, or not in its format (400); a body missing a required top-level field, carrying a top-level field the spec does not define, or with a top-level value of the wrong JSON type, outside its enum or not in its format, including each item of a top-level list (422). Formats use explicit patterns, the same in every SDK: whole number `-?(0|[1-9][0-9]*)`; date `YYYY-MM-DD` on a real calendar day; date-time RFC 3339 with seconds, `T`, and `Z` or `±HH:MM`; uuid hyphenated, all lower or all upper case. Body enums and formats come from the bundled spec. It does **not** check nested objects, rules that join several fields, or how the platform searches and sorts, and it can only refuse what the spec states (for example the spec gives no list of user roles). Code that passes against it still needs one run against a test company before release.

## Upgrading from 0.5

- Nothing breaks. `FirstAlertEvent` gains `rules`, `recipient` and `content`; `AfterCallEvent` gains `recipient` and `content`. Bodies without them read as before (no rules, no recipient, `"full"`).
- The First Alert configuration's webhook methods (`get_first_alert_webhook`, `set_first_alert_webhook`, `test_first_alert_webhook`, `first_alert.test_first_alert_webhook`) now issue a `DeprecationWarning`; once your platform has First Alert on the webhook routes, move to a location webhook carrying `first_alert_triggered` (table under "Configure"); they are removed no sooner than 90 days after the notice, in a new major SDK version. The monitored-number methods are unchanged.
- New: personal webhooks (`list_user_webhooks`, `create_user_webhook`, `list_my_webhooks`, `create_my_webhook`). A refused owner is `ValidationError` with code `WEBHOOK_OWNER_NOT_ELIGIBLE`.

## Upgrading from 0.4

- Nothing breaks. The After Call automation methods (`get_after_call_webhook`, `save_after_call_webhook` / `set_after_call_webhook`, `test_after_call_webhook`) now issue a `DeprecationWarning`; move to the webhook methods (table under "Configure") before 5 April 2027.
- Add `verify_webhook` to your receiver once signing is on for your platform, and drop requests whose `webhook-id` you have already processed. New error `WebhookSignatureError`.
- Conversation reads now work with a frontline user's own API key: replace `Client(email, password)` with `Client(api_key=...)` and that person's key (created on the web app's API Keys page) before password sign-in is retired on 31 March 2027. The examples read it from `IC_USER_API_KEY`.

## Upgrading from 0.3

- **API keys.** Replace `Client(email, password)` for customer and user management with `Client(api_key=...)` or `Client()` and `IC_API_KEY`. Delete the stored password, then ask support@tresic.cloud to deactivate the password login. Drop `token_store` and `FileTokenStore` for a key client: a key needs no tokens.
- **`CustomerSpec.mfa_off` is deprecated.** With a key it raises `ApiKeyNotAllowedError` before any request; with a password it still works and warns. Leave it out.
- **Password sign-in** still works and warns once (`DeprecationWarning`); it is removed in the release after 31 March 2027. Conversation integrations move to the user's own key: the frontline integration user creates their own API key on the web app's API Keys page, then replace `Client(email, password)` with `Client(api_key=...)`.
- New error `ApiKeyNotAllowedError`. Catch it beside `AuthError` if your code reads or changes the MFA settings.

## Upgrading from 0.2

- `Client(email, password, *, ...)`: only email and password by position.
- **Connectors in account helpers:** a connector that does not settle, or ends in error, arrives as `AccountError` (step `"connectors"`) whose cause is `ConnectorTimeoutError` or `ConnectorError`, once everything else is built. A 0.2-style `except ConnectorTimeoutError` around `add_team` no longer catches it:

```python
try:
    admin.accounts.add_team(customer, team, connector)
except AccountError as err:
    if err.find(ConnectorTimeoutError):     # still settling: run add_team again later
        ...
    elif err.find(ConnectorError):          # ended in error: check state_reason, fix the key, run again
        ...
```

  The settle timeout is `ConnectorSpec.timeout` (600 s). The client's `timeout=` and the `timeout=` argument of the low-level `connectors.create_connector`, `reactivate_connector` and `deactivate_connector` methods apply only to those methods and HTTP attempts.
- `Deduplicator.is_duplicate` is gone: `seen(event)` checks, `remember(event)` records after your write (see "Receive").
- Account results are typed (`AlertActivation`, `LicenseReport`, ...) but still read like the 0.2 dicts.
- See `CHANGELOG.md` for every breaking change.

## Running helpers from more than one process

Account helpers read, merge and write whole lists. Two processes changing the same customer at once can each read the old list and write back their own version, and one change is lost; two runs of `create_customer` for a new customer can create it twice. Run at most one account helper per customer at a time. On one machine, a file lock is enough:

```python
import fcntl

def with_customer_lock(company_id, fn):
    with open(f"/tmp/ic-customer-{company_id}.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)                    # waits for any other process on this machine
        return fn()

with_customer_lock(company_id, lambda: admin.accounts.add_base_user(company_id, person, team=team, line="2101"))
```

Across several machines, use your database: a row per customer, locked for the length of a transaction. This works in any SQL database with row locks:

```sql
CREATE TABLE customer_locks (company_id VARCHAR(128) PRIMARY KEY);
```

```python
def with_customer_lock(conn, company_id, fn):
    with conn:                                            # one transaction around the helper call
        cur = conn.cursor()
        try:
            cur.execute("INSERT INTO customer_locks (company_id) VALUES (%s)", (company_id,))
        except IntegrityError:                            # the row exists already: fine
            conn.rollback()
        cur.execute("SELECT company_id FROM customer_locks WHERE company_id = %s FOR UPDATE", (company_id,))
        return fn()                                       # others wait here; the lock ends with the transaction
```

Use your driver's parameter style and its unique-violation error (or the database's insert-if-missing form).

For a new customer, lock on a key you already have (your own account id) until `create_customer` returns and you have stored `company_id`.

## How many requests

Measured against `intelligence_cloud.testing` with a fresh client (one `GET /me` included, sign-in not counted); a test pins these numbers. The published limits are **5 requests a second per user, bursts of 20, and 50,000 a day per company**.

| Helper | 1-team customer | 10-team customer |
|---|---|---|
| `create_customer` (first run, one team) | 34 | 34 |
| `add_team` (the 2nd team; the 10th team) | n/a | 23; 23 (241 for all ten teams) |
| `create_customer`, re-run | 18 | 18 |
| `add_base_user` (customer passed as a company id) | 36 | 90 |
| `add_base_manager` (on every team, Customer object) | 32 | 158 |
| `activate_alerts` (Customer object; company id), rules off before the call | 15; 21 | 105; 120 |
| `set_alerts` (both phrase alerts, Customer object) | 8 | 62 |
| `sync_lines` (Customer object; company id) | 11; 19 | 65; 100 |
| `license_report` (Customer object; company id) | 8; 16 | 35; 70 |
| `calls` (one page) | 2 | 2 |
| `brief` | 3 | 3 |

A helper given a company id reads the whole layout first (for a 1-team customer 9 requests: the company, its locations, and each location's groups, rules and connectors, plus the domains); given a `Customer` object it reads only the location list it checks the object against (1 request), plus the groups and rules of each team whose ids it uses (2 per team), so passing the object saves 8 requests on a 1-team customer and 35 on a 10-team one for `sync_lines` and `license_report`. **Worked total:** setting up a ten-team customer end to end with a `Customer` object (create, nine `add_team`, both phrase alerts, one manager per team, three Base Users per team, activate) takes **2,497 requests**, about **8.3 minutes** at 5 requests a second (a test pins it).

The counts assume a freshly seeded customer with two Base Users per team and one manager, alert rules off before `activate_alerts`, a connector that settles at its first check, and the customer passed as an object to `add_team`. **Each further 10 seconds a new connector takes to settle adds one request per connector** (one status check). At 5 a second a 10-team `add_base_manager` takes about 30 seconds; the client's retries absorb short 429 bursts.

## Examples

The examples ship in the source distribution and the source repository, not in the wheel. Each uses the fictional customer Riverbend Auto Group.

| File | Shows | Sign-in |
|---|---|---|
| `examples/whoami.py` | Sign in and print the role | either |
| `examples/export_calls.py` | Export yesterday's calls to CSV (ids, dates, sentiment, duration) | user |
| `examples/create_customer.py` | Create a customer, add a Base User and a Base Manager, switch the alerts on (dry run unless `--apply`; phrase lists from the files in `IC_THREAT_PHRASES_FILE` and `IC_UPSET_PHRASES_FILE`, optional) | admin |
| `examples/my_day.py` | A person's day: today's call briefs, open tasks and alerts, with masked numbers and no content in logs | user |
| `examples/webhook_receiver.py` | An After Call receiver: signature check with `verify_webhook` when `IC_WEBHOOK_SECRET` is set, 256 KB cap, a persistent queue keyed on call id where newer data replaces older, exact re-deliveries skipped (`--self-test` to try it offline) | user (worker) |
| `examples/after-call-sample.json` | A sample After Call event for local tests | none |
| `examples/signed_webhooks.py` | Create a location's webhook and keep its signing secret, switch secrets, send a test, list and resend failed deliveries (`--self-test` signs and verifies offline) | admin |
| `examples/alert_webhook_receiver.py` | A First Alert receiver that fetches each alert and its call (`--self-test` to try it offline) | user |

Administrator examples read `IC_API_KEY` (a full-access reseller admin key; `IC_ADMIN_EMAIL` and `IC_ADMIN_PASSWORD` still work, deprecated); the others read `IC_USER_API_KEY`, a frontline user's own key (`IC_USER_EMAIL` and `IC_USER_PASSWORD` still work, deprecated). `whoami.py` uses whichever is set.

## Regenerating from the spec

`src/intelligence_cloud/_generated.py` and `data/spec.json` are generated from `openapi.yaml` (download it from https://docs.intelligence.cloud/openapi.yaml):

```bash
uv run --with pyyaml python tools/generate.py openapi.yaml          # rewrite both files
uv run --with pyyaml python tools/generate.py openapi.yaml --check  # exit 1 if either is out of date
```

## License

Intelligence Cloud SDK Licence. Copyright (c) 2026 Creo Solutions, Inc. d/b/a Tresic. Partners, their customers and contractors working for either may use, copy, modify and distribute the SDK solely to access Intelligence Cloud. Use of the API is governed by the Intelligence Cloud API and SDK Terms (https://docs.intelligence.cloud/terms/api) and your agreement with Tresic or your provider. Provided as is. See `LICENSE`.
