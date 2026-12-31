"""The only object tools receive: the conversation layer's reads, and nothing that writes.

Tools never see the :class:`~intelligence_cloud.Client`. This wrapper keeps it in a closure and exposes a
fixed list of read methods; numbers stay masked (the client is created with ``mask_numbers=True`` and this
wrapper refuses one that is not).
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from ..conversations import mask_number

READS = ("me", "teams", "calls", "brief", "transcript", "recording_link", "caller_history", "open_tasks",
         "alerts", "alert", "topics", "reference")


class ReadOnlyConversations:
    """``me``, ``teams``, ``calls``, ``brief``, ``transcript``, ``recording_link``, ``caller_history``,
    ``open_tasks``, ``alerts``, ``alert``, ``topics``, ``reference`` and ``visible_locations``."""

    __slots__ = tuple("_" + n for n in READS) + ("_visible", "_profile", "_mask", "_call_page", "_alert_page", "_call_count",
                                                                   "_alert_count")

    def __init__(self, client: Any):
        if getattr(client, "mask_numbers", None) is not True:
            raise ValueError("the connector needs a client that masks numbers")
        conv = client.conversations
        for name in READS:
            object.__setattr__(self, "_" + name, getattr(conv, name))

        def visible() -> List[Dict[str, Any]]:
            conv._require_user()  # an administrator login is refused here too
            return [dict(loc) for loc in client.account.iter_visible_locations()]
        object.__setattr__(self, "_visible", visible)

        def profile() -> Dict[str, Any]:
            return {"enabled_products": list(conv._require_user().get("enabled_products") or [])}
        object.__setattr__(self, "_profile", profile)

        # One page of the call or alert list, for the analysis tools: the rows stay inside the tool, which keeps
        # only the fields it is allowed to return.
        def call_page(since: Any, until: Any, team_id: Optional[str], cursor: Optional[str], limit: int) -> Any:
            conv._require_user()
            return client.calls.list_calls(date_from=since, date_to=until, location_id=team_id, cursor=cursor,
                                           limit=limit)

        def alert_page(since: Any, until: Any, team_id: Optional[str], cursor: Optional[str], limit: int) -> Any:
            conv._require_user()
            return client.alerts.list_alerts(date_from=since, date_to=until, location_id=team_id, cursor=cursor,
                                             limit=limit)
        def count(lister: Any, since: Any, until: Any, team_id: Optional[str], **filters: Any) -> Optional[int]:
            conv._require_user()
            page = lister(date_from=since, date_to=until, location_id=team_id, limit=1,
                          **{k: v for k, v in filters.items() if v is not None})
            return page.total if isinstance(page.total, int) and not isinstance(page.total, bool) else None

        def call_count(since: Any, until: Any, team_id: Optional[str], status: Optional[str] = None,
                       sentiment: Optional[str] = None) -> Optional[int]:
            return count(client.calls.list_calls, since, until, team_id, status=status, sentiment=sentiment)

        def alert_count(since: Any, until: Any, team_id: Optional[str]) -> Optional[int]:
            return count(client.alerts.list_alerts, since, until, team_id)
        object.__setattr__(self, "_call_page", call_page)
        object.__setattr__(self, "_alert_page", alert_page)
        object.__setattr__(self, "_call_count", call_count)
        object.__setattr__(self, "_alert_count", alert_count)
        object.__setattr__(self, "_mask", mask_number)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("read-only")

    def me(self): return self._me()
    def teams(self): return self._teams()
    def calls(self, **kw): return self._calls(**kw)
    def brief(self, call_id: str): return self._brief(call_id)
    def transcript(self, call_id: str): return self._transcript(call_id)
    def recording_link(self, call_id: str): return self._recording_link(call_id)
    def caller_history(self, number: str, **kw): return self._caller_history(number, **kw)
    def open_tasks(self, **kw): return self._open_tasks(**kw)
    def alerts(self, **kw): return self._alerts(**kw)
    def alert(self, alert_id: str): return self._alert(alert_id)
    def topics(self, **kw): return self._topics(**kw)
    def reference(self, item: Any): return self._reference(item)
    def visible_locations(self) -> List[Dict[str, Any]]: return self._visible()
    def profile(self) -> Dict[str, Any]: return self._profile()

    def call_page(self, since, until, team_id, cursor, limit):
        return self._call_page(since, until, team_id, cursor, limit)

    def alert_page(self, since, until, team_id, cursor, limit):
        return self._alert_page(since, until, team_id, cursor, limit)

    def call_count(self, since, until, team_id, status=None, sentiment=None):
        """The number of calls matching the filters: one list read with limit=1 (the page's total)."""
        return self._call_count(since, until, team_id, status, sentiment)

    def alert_count(self, since, until, team_id):
        return self._alert_count(since, until, team_id)

    def masked(self, number: Optional[str]) -> Optional[str]:
        return self._mask(number)


ReadsFactory = Callable[[], ReadOnlyConversations]
