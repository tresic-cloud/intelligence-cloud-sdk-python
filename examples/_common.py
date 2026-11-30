"""Shared by the examples: a client from the environment.

Administrator examples read IC_ADMIN_EMAIL / IC_ADMIN_PASSWORD. Examples that act as a person read
IC_USER_EMAIL / IC_USER_PASSWORD (the older IC_DATA_EMAIL / IC_DATA_PASSWORD still work here).
"""
import os
import sys

from intelligence_cloud import Client

PAIRS = {"admin": ("IC_ADMIN_EMAIL", "IC_ADMIN_PASSWORD"), "user": ("IC_USER_EMAIL", "IC_USER_PASSWORD")}
OLD_NAMES = {"user": ("IC_DATA_EMAIL", "IC_DATA_PASSWORD")}


def client_from_env(kind: str = "user") -> Client:
    """kind: "admin", "user", or "any" (the first pair that is set)."""
    kinds = ["admin", "user"] if kind == "any" else [kind]
    for k in kinds:
        for e, p in [PAIRS[k]] + ([OLD_NAMES[k]] if k in OLD_NAMES else []):
            email, password = os.environ.get(e), os.environ.get(p)
            if email and password:
                return Client(email, password, user_agent="ic-examples/0.3")
    names = " or ".join(f"{PAIRS[k][0]} and {PAIRS[k][1]}" for k in kinds)
    sys.exit(f"Set {names}.")
