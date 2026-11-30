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

    __slots__ = tuple("_" + n for n in READS) + ("_visible", "_mask")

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

    def masked(self, number: Optional[str]) -> Optional[str]:
        return self._mask(number)


ReadsFactory = Callable[[], ReadOnlyConversations]
