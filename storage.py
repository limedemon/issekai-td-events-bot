"""Thread-safe atomic JSON persistence for chat targets and event deduplication state."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional


def write_atomic_json(path: str, data: Any) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def read_json_safe(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


class TargetStore:
    """Stores every Telegram group, supergroup, and channel (ТГК) where the bot can post."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        raw = read_json_safe(path, {"chats": {}})
        chats = raw.get("chats") if isinstance(raw, dict) else {}
        self._chats: Dict[str, Dict[str, Any]] = chats if isinstance(chats, dict) else {}

    def _save_unlocked(self) -> None:
        write_atomic_json(self.path, {"chats": self._chats})

    def upsert_chat(
        self,
        chat_id: int,
        chat_type: str,
        title: str,
        username: Optional[str],
        can_write: bool,
        status: str,
        reason: str = "",
    ) -> Dict[str, Any]:
        key = str(chat_id)
        now = int(time.time())
        with self._lock:
            existing = self._chats.get(key, {})
            rec: Dict[str, Any] = {
                "chat_id": int(chat_id),
                "type": chat_type,
                "title": title or existing.get("title") or str(chat_id),
                "username": username or existing.get("username"),
                "can_write": bool(can_write),
                "enabled": bool(can_write),
                "muted": bool(existing.get("muted", False)),
                "status": status,
                "reason": reason,
                "added_at": existing.get("added_at", now),
                "updated_at": now,
            }
            self._chats[key] = rec
            self._save_unlocked()
            return dict(rec)

    def mark_unavailable(self, chat_id: int, reason: str) -> None:
        key = str(chat_id)
        with self._lock:
            rec = self._chats.get(key)
            if not rec:
                return
            rec["can_write"] = False
            rec["enabled"] = False
            rec["reason"] = reason
            rec["updated_at"] = int(time.time())
            self._save_unlocked()

    def migrate_chat_id(self, old_chat_id: int, new_chat_id: int) -> Optional[Dict[str, Any]]:
        old_key = str(old_chat_id)
        new_key = str(new_chat_id)
        with self._lock:
            rec = self._chats.pop(old_key, None)
            if not rec:
                return None
            rec["chat_id"] = int(new_chat_id)
            rec["type"] = "supergroup"
            rec["updated_at"] = int(time.time())
            self._chats[new_key] = rec
            self._save_unlocked()
            return dict(rec)

    def set_muted(self, chat_id: int, muted: bool) -> bool:
        key = str(chat_id)
        with self._lock:
            rec = self._chats.get(key)
            if not rec:
                return False
            rec["muted"] = bool(muted)
            rec["updated_at"] = int(time.time())
            self._save_unlocked()
            return True

    def get(self, chat_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self._chats.get(str(chat_id))
            return dict(rec) if rec else None

    def get_broadcast_targets(self) -> List[Dict[str, Any]]:
        with self._lock:
            out = [
                dict(rec)
                for rec in self._chats.values()
                if rec.get("enabled")
                and rec.get("can_write")
                and not rec.get("muted")
                and rec.get("type") in ("group", "supergroup", "channel")
            ]
        out.sort(key=lambda r: (r.get("type", ""), (r.get("title") or "").lower()))
        return out

    def list_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            out = [dict(rec) for rec in self._chats.values()]
        out.sort(key=lambda r: (not bool(r.get("enabled")), r.get("type", ""), (r.get("title") or "").lower()))
        return out


class EventStateStore:
    """Remembers last announced global events so restarts never cause duplicate spam."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        raw = read_json_safe(path, {"events": {}})
        events = raw.get("events") if isinstance(raw, dict) else {}
        self._events: Dict[str, Dict[str, Any]] = events if isinstance(events, dict) else {}

    def _save_unlocked(self) -> None:
        write_atomic_json(self.path, {"events": self._events})

    def get_event(self, kind: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._events.get(kind, {}))

    def set_event(self, kind: str, data: Dict[str, Any]) -> None:
        with self._lock:
            self._events[kind] = dict(data)
            self._save_unlocked()

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._events.items()}
