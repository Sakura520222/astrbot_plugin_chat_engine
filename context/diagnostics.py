"""A bounded, in-memory journal for Chat Engine's message decisions."""

from collections import OrderedDict, deque
from time import monotonic
from uuid import uuid4

from ..utils import shanghai_now_iso


class ReplyDiagnostics:
    def __init__(self):
        self._sessions = OrderedDict()

    def begin(self, key: str, umo: str, message_id: str) -> dict:
        rows = self._sessions.setdefault(key, deque(maxlen=50))
        self._sessions.move_to_end(key)
        if len(self._sessions) > 128:
            self._sessions.popitem(last=False)
        row = {
            "id": uuid4().hex,
            "message_id": message_id[:128],
            "created_at": shanghai_now_iso(),
            "status": "received",
            "providers": [],
            "memory": [],
            "steps": [],
            "_start": monotonic(),
            "_umo": umo,
        }
        rows.append(row)
        return row

    def find(self, key: str, umo: str, message_id: str) -> dict | None:
        if not message_id:
            return None
        return next(
            (
                row
                for row in reversed(self._sessions.get(key, ()))
                if row["_umo"] == umo and row["message_id"] == message_id[:128]
            ),
            None,
        )

    def recent(self, key: str, umo: str) -> list[dict]:
        return [
            {k: v for k, v in row.items() if not k.startswith("_")}
            for row in reversed(self._sessions.get(key, ()))
            if row["_umo"] == umo
        ]

    def keys(self) -> set[str]:
        return set(self._sessions)

    def origins(self, key: str) -> set[str]:
        return {row["_umo"] for row in self._sessions.get(key, ()) if row["_umo"]}

    @staticmethod
    def note(row: dict | None, status: str) -> None:
        if row is not None:
            row["status"] = status
            row["elapsed_ms"] = round((monotonic() - row["_start"]) * 1000)
            if len(row["steps"]) < 24:
                row["steps"].append({"status": status, "elapsed_ms": row["elapsed_ms"]})
