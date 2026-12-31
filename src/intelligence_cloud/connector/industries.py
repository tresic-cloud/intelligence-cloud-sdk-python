"""The industries (verticals) this connector knows, by id, each marked healthcare or not.

The health check decides on a team's ``vertical_id``: an id in this table that is not healthcare may be
served; a healthcare id is refused; an id that is not in the table is refused as unknown. An industry the
service adds later is therefore refused until this table is updated and a new connector is released. A
team's industry name is used only as an extra reason to refuse, never as a reason to allow.

The table is filled from the service's published industry list (``GET /verticals``).
"""
from __future__ import annotations

from typing import Dict, NamedTuple


class Industry(NamedTuple):
    key: str
    healthcare: bool


# Read from the service's industry list on 2026-11-30. vertical_id -> (key, healthcare).
KNOWN_INDUSTRIES: Dict[str, Industry] = {
    "019d8c8b-d10c-7b28-8158-886a83220256": Industry("auto-dealerships", False),
    "019d8c8b-f563-7b28-ba80-89630394b9f3": Industry("b2b-saas", False),
    "019d8c8b-dad4-7b28-9ac0-6ff15d57c216": Industry("contact-centers-bpos", False),
    "019d8c8b-d794-7b28-b291-0482b26b484d": Industry("csps-msps", False),
    "019d8c8b-e485-7b28-b886-b17ee6ab841b": Industry("general-smbs", False),
    "019d8c8b-ee90-7b28-8d66-d76787634f91": Industry("higher-education", False),
    "019d8c8b-d448-7b28-bc7f-db70f4766a89": Industry("home-services", False),
    "019d8c8b-c886-7b28-935c-c6a7513e00f2": Industry("hospitality", False),
    "019d8c8b-de17-7b28-a28a-8258a7cf0559": Industry("insurance", False),
    "019d8c8b-e7dd-7b28-b609-3a579bb9ae03": Industry("k12-education", False),
    "019d8c8b-c533-7b28-9cfb-59c3b5680ad4": Industry("legal", False),
    "019d8c8b-c1dd-7b28-a239-f707dcc14776": Industry("outpatient-healthcare", True),
    "019d8c8b-f214-7b28-9fe3-d67eaca77528": Industry("real-estate", False),
    "019d8c8b-eb32-7b28-b0a5-36ca15a0abd5": Industry("recruiting", False),
    "019d8c8b-e157-7b28-a7c5-6a3f2645cf84": Industry("retail-ecommerce", False),
    "019d8c8b-cbc0-7b28-802a-fd6f60b8fc05": Industry("sales-teams", False),
}
