"""Show whose credential this is: IC_API_KEY (an admin key) or IC_USER_API_KEY (a person's own key)."""
from _common import client_from_env

with client_from_env("any") as client:
    me = client.intelligence.whoami()
    print(f"role={me.get('role')} locations={len(me.get('location_ids') or [])} products={me.get('enabled_products')}")
