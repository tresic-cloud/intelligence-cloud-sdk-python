"""A person's day: today's calls, open tasks and alerts. The person's own login.

    IC_DATA_EMAIL=... IC_DATA_PASSWORD=... python my_day.py

Caller numbers are shown as their last four digits. Printing a brief shows only its id and time,
so this script prints the fields it means to show and writes nothing to logs.
"""
from _common import client_from_env
from intelligence_cloud import WrongLoginError

with client_from_env("data") as client:
    conv = client.conversations
    try:
        me = conv.me()
    except WrongLoginError as exc:
        raise SystemExit(str(exc))
    print(f"Signed in as {me.name}; teams: {', '.join(t.name for t in me.teams if t.kind == 'team')}")

    calls = conv.calls(limit=20)  # today, newest first
    print(f"\nCalls today: {len(calls)}")
    for b in calls:
        when = b.when.astimezone().strftime("%H:%M") if b.when else "--:--"
        print(f"  {when}  {b.direction or '':<9} {b.caller_number or '':<8} {b.sentiment or ''}")

    tasks = conv.open_tasks()
    print(f"\nOpen tasks: {len(tasks)}")
    for t in tasks[:10]:
        print(f"  {t.due_date or 'no date':<10}  {t.title}")

    alerts = conv.alerts(limit=20)
    print(f"\nAlerts today: {len(alerts)}")
    for a in alerts:
        print(f"  {', '.join(a.alerts)}  call {conv.reference(a).id}")
