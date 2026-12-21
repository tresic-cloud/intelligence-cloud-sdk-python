"""Test your integration with no account: a fake Intelligence Cloud API.

    from intelligence_cloud.testing import FAKE_API_KEY, FakeAPI

    api = FakeAPI()
    seeded = api.seed_customer()                    # "Riverbend Auto Group", fictional
    admin = api.client(api_key=FAKE_API_KEY)        # or api.client(role="admin"): email and password
    admin.accounts.add_base_user(seeded.customer, PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"),
                                 team=seeded.customer.teams[0], line="2109")
    assert ("POST", f"/companies/{seeded.company_id}/users") in api.writes

    api.seed_calls(3)
    me = api.client(role="user", as_user="dana.cho@example.com", api_key=api.new_api_key())  # her own key
    briefs = me.conversations.calls()               # or api.client(role="user"): email and password

``FakeAPI.client`` returns a real :class:`~intelligence_cloud.Client`, so your code runs unchanged. The
fake keeps its state in memory, refuses requests the published spec does not define, and has knobs for
the failures your code must handle. It is supported: its names follow the SDK's version.
"""
from ._fake import (CONNECTOR_OUTCOMES, FAKE_API_KEY, FAKE_REVOKED_API_KEY, FakeAPI, FakeRequest, SeededCustomer,
                    SeededPerson, new_id)

__all__ = ["FakeAPI", "FakeRequest", "SeededCustomer", "SeededPerson", "CONNECTOR_OUTCOMES", "new_id",
           "FAKE_API_KEY", "FAKE_REVOKED_API_KEY"]
