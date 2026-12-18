"""Shared by the examples: a client from the environment.

Administrator examples read IC_API_KEY (a full-access reseller admin key). Examples that act as a person
(conversation data: calls, alerts, tasks, insights) read IC_USER_API_KEY, that person's own API key: a
frontline user creates it on the web app's API Keys page, and it acts exactly as they do. The deprecated
email and password still work when no key is set: IC_ADMIN_EMAIL / IC_ADMIN_PASSWORD and IC_USER_EMAIL /
IC_USER_PASSWORD (the older IC_DATA_EMAIL / IC_DATA_PASSWORD still work here).
"""
import os
import sys

from intelligence_cloud import Client

KEYS = {"admin": "IC_API_KEY", "user": "IC_USER_API_KEY"}
PAIRS = {"admin": ("IC_ADMIN_EMAIL", "IC_ADMIN_PASSWORD"), "user": ("IC_USER_EMAIL", "IC_USER_PASSWORD")}
OLD_NAMES = {"user": ("IC_DATA_EMAIL", "IC_DATA_PASSWORD")}


def client_from_env(kind: str = "user") -> Client:
    """kind: "admin", "user", or "any" (the first key that is set, then the first email and password)."""
    kinds = ["admin", "user"] if kind == "any" else [kind]
    for k in kinds:
        key = os.environ.get(KEYS[k])
        if key:
            return Client(api_key=key, user_agent="ic-examples/0.4")
    for k in kinds:
        for e, p in [PAIRS[k]] + ([OLD_NAMES[k]] if k in OLD_NAMES else []):
            email, password = os.environ.get(e), os.environ.get(p)
            if email and password:
                return Client(email, password, user_agent="ic-examples/0.4")
    names = " or ".join(f"{KEYS[k]} (or {PAIRS[k][0]} and {PAIRS[k][1]}, deprecated)" for k in kinds)
    sys.exit(f"Set {names}.")
