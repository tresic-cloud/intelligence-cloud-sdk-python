"""Manage a location's signed webhook: create it, keep its signing secret, switch secrets, send a test and
resend failed deliveries.

    IC_API_KEY=... python signed_webhooks.py create <location_id> <https url> [--drops-duplicates]
    IC_API_KEY=... python signed_webhooks.py show <location_id>
    IC_API_KEY=... python signed_webhooks.py new-secret <webhook_id>
    IC_API_KEY=... python signed_webhooks.py test <webhook_id>
    IC_API_KEY=... python signed_webhooks.py failed <webhook_id> [--resend]
    python signed_webhooks.py --self-test

- `create` makes the location's After Call webhook (event `end_of_call_summary`) and writes its first
  signing secret to the file named by IC_SECRET_FILE (default ./ic-webhook-secret, created readable by you
  only). It is the one time the secret comes back without a view: put it in your secret store and give it
  to your receiver as IC_WEBHOOK_SECRET (see webhook_receiver.py).
- `--drops-duplicates` ticks "My receiver drops repeated events": tick it only when your receiver drops a
  request whose webhook-id it has already processed. Requests whose outcome is unknown are then sent again.
- `new-secret` creates a new secret. The old one keeps signing for 24 hours: every request carries two
  signatures, so deploy the new secret to your receiver within that time.
- `failed` lists the deliveries that failed; `--resend` starts a fresh round for each one whose body is
  still kept (30 days). The receiver gets the same webhook-id and body.
- Nothing here prints a secret, a webhook address or an event body.
- `--self-test` signs a sample event with a made-up secret and checks it with verify_webhook, offline.
"""
import os
import sys

from intelligence_cloud import (
    ApiError,
    ConflictError,
    NotFoundError,
    WebhookSignatureError,
    unwrap,
    verify_webhook,
)

SECRET_FILE = os.environ.get("IC_SECRET_FILE", "ic-webhook-secret")


def keep_secret(value: str) -> None:
    """Write the secret to a file only you can read. Never print it."""
    fd = os.open(SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value + "\n")
    print(f"signing secret written to {SECRET_FILE}: move it to your secret store, then delete the file")


def create(admin, location_id: str, url: str, drops_duplicates: bool) -> None:
    try:
        hook = unwrap(admin.webhooks.create_location_webhook(location_id, {
            "url": url, "events": ["end_of_call_summary"], "receiver_drops_duplicates": drops_duplicates}))
    except ConflictError:
        sys.exit("This location already has an After Call webhook: use `show` and change it in the app, or "
                 "client.webhooks.update_webhook(webhook_id, {...}).")
    print(f"webhook {hook['id']} created, enabled={hook['enabled']}")
    keep_secret(hook["signing_secret"])


def show(admin, location_id: str) -> None:
    for hook in unwrap(admin.webhooks.list_location_webhooks(location_id)) or []:
        print(f"webhook {hook['id']}: events={hook['events']} enabled={hook['enabled']} "
              f"drops_duplicates={hook['receiver_drops_duplicates']} secret ends ...{hook['signing_secret_last4']}")
        for s in unwrap(admin.webhooks.list_webhook_signing_secrets(hook["id"])) or []:
            print(f"  secret {s['id']} ...{s['last4']} ({s['created_via']}), expires {s['expires_at'] or 'never'}")


def new_secret(admin, webhook_id: str) -> None:
    created = unwrap(admin.webhooks.create_webhook_signing_secret(webhook_id))
    previous = created.get("previous")
    if previous:
        print(f"the previous secret ...{previous['last4']} keeps signing until {previous['expires_at']}")
    keep_secret(created["signing_secret"])


def test(admin, webhook_id: str) -> None:
    result = unwrap(admin.webhooks.test_webhook(webhook_id))
    print(f"test {result['status']}: HTTP {result['http_status']}, {result['duration_ms']} ms, "
          f"error {result['error_class'] or 'none'}")


def failed(admin, webhook_id: str, resend: bool) -> None:
    for d in admin.webhooks.iter_webhook_deliveries(webhook_id, status="failed"):
        print(f"delivery {d['id']} (call {d['subject_id']}): {d['attempt_count']} attempts, "
              f"last HTTP {d['last_http_status']} {d['last_error_class'] or ''}")
        if not resend:
            continue
        if d["body_cleared"]:
            print("  older than 30 days: its body was cleared, it cannot be resent")
            continue
        try:
            admin.webhooks.resend_webhook_delivery(webhook_id, d["id"])
            print("  resent")
        except ConflictError:
            print("  not resent: still sending, or the webhook is off")


def self_test() -> None:
    import base64
    import secrets

    from intelligence_cloud.testing import sign_webhook

    secret = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
    body = b'{"type": "end_of_call_summary", "is_test": true}'
    headers = sign_webhook(body, secret)
    print("signed request accepted, webhook-id", verify_webhook(body, headers, secret))
    try:
        verify_webhook(body + b" ", headers, secret)
    except WebhookSignatureError as err:
        print("changed body refused:", err.reason)


def main(argv) -> None:
    if "--self-test" in argv:
        return self_test()
    if len(argv) < 2:
        sys.exit(__doc__)
    from _common import client_from_env
    admin = client_from_env("admin")
    command, target = argv[0], argv[1]
    try:
        if command == "create" and len(argv) >= 3:
            create(admin, target, argv[2], "--drops-duplicates" in argv)
        elif command == "show":
            show(admin, target)
        elif command == "new-secret":
            new_secret(admin, target)
        elif command == "test":
            test(admin, target)
        elif command == "failed":
            failed(admin, target, "--resend" in argv)
        else:
            sys.exit(__doc__)
    except NotFoundError:
        sys.exit("Not found, or outside what this key can see. If the location is yours, the webhook routes "
                 "may not be on for your platform yet: keep using the After Call webhook until they are.")
    except ApiError as e:  # status, code and request id only: never the server's text
        sys.exit(f"Intelligence Cloud error {e.status} {e.code} request_id={e.request_id}")


if __name__ == "__main__":
    main(sys.argv[1:])
