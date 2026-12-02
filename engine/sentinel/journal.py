"""LOGGER: append-only, hash-chained JSONL. Editing any past line breaks verification."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from typing import Any

GENESIS = "GENESIS"


def _digest(prev: str, body: dict[str, Any]) -> str:
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256((prev + "|" + canon).encode()).hexdigest()


class Journal:
    def __init__(self, path: str | None):
        self.path = path
        self.prev = GENESIS
        self.seq = 0
        self._lock = threading.Lock()
        self.tail: list[dict[str, Any]] = []
        if path:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        if line.strip():
                            rec = json.loads(line)
                            self.prev, self.seq = rec["hash"], rec["seq"]

    def log(self, event: str, **data: Any) -> dict[str, Any]:
        with self._lock:
            self.seq += 1
            body = {"seq": self.seq, "ts": datetime.now(timezone.utc).isoformat(),
                    "event": event, "data": data}
            rec = {**body, "prev": self.prev, "hash": _digest(self.prev, body)}
            self.prev = rec["hash"]
            if self.path:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, default=str) + "\n")
            self.tail = (self.tail + [rec])[-200:]
            return rec


def verify(path: str) -> tuple[bool, str]:
    prev = GENESIS
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            rec = json.loads(line)
            body = {k: rec[k] for k in ("seq", "ts", "event", "data")}
            if rec["prev"] != prev or rec["hash"] != _digest(prev, body):
                return False, f"chain broken at line {n} (seq {rec.get('seq')})"
            prev = rec["hash"]
    return True, "ok"
