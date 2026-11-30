"""Test your integration with no account: a fake Intelligence Cloud API.

    from intelligence_cloud.testing import FakeAPI

    api = FakeAPI()
    seeded = api.seed_customer()                    # "Riverbend Auto Group", fictional
    admin = api.client(role="admin")
    admin.accounts.add_base_user(seeded.customer, PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"),
                                 team=seeded.customer.teams[0], line="2109")
    assert ("POST", f"/companies/{seeded.company_id}/users") in api.writes

    api.seed_calls(3)
    briefs = api.client(role="user").conversations.calls()

``FakeAPI.client`` returns a real :class:`~intelligence_cloud.Client`, so your code runs unchanged. The
fake keeps its state in memory, refuses requests the published spec does not define, and has knobs for
the failures your code must handle. It is supported: its names follow the SDK's version.
"""
from ._fake import CONNECTOR_OUTCOMES, FakeAPI, FakeRequest, SeededCustomer, SeededPerson, new_id

__all__ = ["FakeAPI", "FakeRequest", "SeededCustomer", "SeededPerson", "CONNECTOR_OUTCOMES", "new_id"]
