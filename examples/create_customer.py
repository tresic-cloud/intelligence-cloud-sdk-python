"""Create a customer, add a Base User and a Base Manager, then switch the alerts on. Admin login.

Dry run by default: prints what it would do. Pass --apply to make the changes.
Phrase lists come from you (ask your Tresic contact): put each list one phrase per line in the files
named by IC_THREAT_PHRASES_FILE and IC_UPSET_PHRASES_FILE. Without them the customer is still
created, and the two phrase alerts are listed in customer.pending until set_alerts adds them.
Running it again with the same input changes nothing.
"""
import os
import sys

from _common import client_from_env
from intelligence_cloud import (AccountError, AlertSetting, AlertSettings, ConnectorSpec, CustomerSpec,
                                PersonSpec, TeamSpec)


def phrases(env_name):
    path = os.environ.get(env_name)
    if not path:
        return None
    with open(path) as fh:
        return [line.strip() for line in fh if line.strip()] or None


threat, upset = phrases("IC_THREAT_PHRASES_FILE"), phrases("IC_UPSET_PHRASES_FILE")
spec = CustomerSpec(
    company_id=os.environ.get("IC_COMPANY_ID") or None,  # store customer.company_id after the first run
    company_name="Riverbend Auto Group",
    admin=PersonSpec("pat.lee@example.com", "Pat", "Lee", phone_number="+15555550100"),
    team=TeamSpec(name="Riverbend - Main", street="1 River Rd", city="Springfield", state="IL",
                  country="US", zipcode="62701", vertical=os.environ.get("IC_VERTICAL", "<vertical id or key>")),
    connector=ConnectorSpec.netsapiens(os.environ.get("IC_PBX_API_URL", "https://pbx.example.com/ns-api/v2"),
                                       os.environ.get("IC_PBX_DOMAIN", "riverbend.example.com"),
                                       os.environ.get("IC_PBX_API_KEY", "")),
    alerts=AlertSettings(customer_threat=AlertSetting(phrases=threat) if threat else None,
                         upset_customer=AlertSetting(phrases=upset) if upset else None),
    mfa_off=True,
)
user = PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz")
manager = PersonSpec("dana.cho@example.com", "Dana", "Cho")

if "--apply" not in sys.argv:
    print(f"Would create {spec.company_name!r} with team {spec.team.name!r} and "
          f"{spec.company_name + ' - Management'!r}, a connector on each,")
    print("five groups on the team, the weekly reports group at Management, and the alerts switched off;")
    print(f"then add Base User {user.email} on line 2101 and Base Manager {manager.email} (own line 2001),")
    print("and switch the alerts on. Phrase lists:",
          "loaded" if threat and upset else "missing (those alerts stay pending)")
    print("Run with --apply to make the changes.")
    sys.exit(0)

with client_from_env("admin") as admin:
    try:
        customer = admin.accounts.create_customer(spec)
        team = customer.teams[0]
        print("company", customer.company_id, "team", team.location_id, "connector", team.connector_status,
              team.connector_state_reason or "")
        if customer.pending:
            print("pending:", ", ".join(customer.pending))
        # Invitations are emailed last, once each person's lines are mapped. invite=False holds them back.
        admin.accounts.add_base_user(customer, user, team=team, line="2101", invite=False)
        admin.accounts.add_base_manager(customer, manager, teams=[team], line="2001", invite=False)
        result = admin.accounts.activate_alerts(customer)
        print("alerts switched on:", len(result["switched_on"]), "teams with no manager:", len(result["no_manager"]))
        print("invitations sent:", len(admin.accounts.send_invitations(customer)))
    except AccountError as exc:
        # Log the step and the error code, not the content. Run the script again to continue.
        sys.exit(f"stopped at {exc.step}: {exc.cause}")
