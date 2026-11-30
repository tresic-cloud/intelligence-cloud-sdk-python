"""The industries (verticals) this connector knows, by id, each marked healthcare or not.

The health check decides on a team's ``vertical_id``: an id in this table marked ``False`` may be served; an id
marked ``True`` (healthcare) is refused; an id that is not in the table is refused as unknown. A team's
industry name is used only as an extra reason to refuse, never as a reason to allow.

This table is filled from the service's published industry list (``GET /verticals``, read with an
administrator login) and released with the connector. Until it is filled, it is empty and every person is
refused with the "could not confirm your teams' industry" message.
"""
from __future__ import annotations

from typing import Dict

# vertical_id -> True when the industry is healthcare. Filled from the published industry list.
KNOWN_INDUSTRIES: Dict[str, bool] = {}
