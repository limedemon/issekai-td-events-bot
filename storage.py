"""Thread-safe atomic JSON persistence for chat targets, event state, and live timer messages."""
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


class ActiveMessagesStore:
    """Tracks live countdown posts (chat_id + message_id) across restarts so timers keep ticking cleanly."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        raw = read_json_safe(path, {"messages": {}})
        msgs = raw.get("messages") if isinstance(raw, dict) else {}
        self._msgs: Dict[str, Dict[str, Any]] = msgs if isinstance(msgs, dict) else {}

    @staticmethod
    def _key(chat_id: int, message_id: int) -> str:
        return f"{chat_id}:{message_id}"

    def _save_unlocked(self) -> None:
        write_atomic_json(self.path, {"messages": self._msgs})

    def add_message(
        self,
        chat_id: int,
        message_id: int,
        kind: str,
        mult: float,
        end_time: int,
        last_text: str,
        is_test: bool = False,
        has_photo: bool = False,
    ) -> None:
        k = self._key(chat_id, message_id)
        now = time.time()
        with self._lock:
            self._msgs[k] = {
                "chat_id": int(chat_id),
                "message_id": int(message_id),
                "kind": kind,
                "mult": float(mult),
                "end_time": int(end_time),
                "last_text": last_text,
                "last_edit_at": now,
                "next_edit_at": now + 5.0,
                "is_test": bool(is_test),
                "has_photo": bool(has_photo),
            }
            self._save_unlocked()

    def update_event_params(self, kind: str, mult: float, end_time: int) -> int:
        """Updates mult/end_time on all live non-test messages of a given event kind (extension/upgrade/stop)."""
        updated = 0
        now = time.time()
        with self._lock:
            for rec in self._msgs.values():
                if rec.get("kind") == kind and not rec.get("is_test"):
                    rec["mult"] = float(mult)
                    rec["end_time"] = int(end_time)
                    rec["next_edit_at"] = now  # trigger immediate refresh
                    updated += 1
            if updated:
                self._save_unlocked()
        return updated

    def count_live_for_kind(self, kind: str) -> int:
        with self._lock:
            return sum(
                1 for rec in self._msgs.values()
                if rec.get("kind") == kind and not rec.get("is_test")
            )

    def list_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._msgs.values()]

    def mark_edited(self, chat_id: int, message_id: int, new_text: str, next_edit_at: float) -> None:
        k = self._key(chat_id, message_id)
        with self._lock:
            rec = self._msgs.get(k)
            if not rec:
                return
            rec["last_text"] = new_text
            rec["last_edit_at"] = time.time()
            rec["next_edit_at"] = float(next_edit_at)
            # No disk flush required on every 5-sec tick; persisted on add/remove/param change

    def defer_edit(self, chat_id: int, message_id: int, next_edit_at: float) -> None:
        k = self._key(chat_id, message_id)
        with self._lock:
            rec = self._msgs.get(k)
            if not rec:
                return
            rec["next_edit_at"] = float(next_edit_at)

    def remove(self, chat_id: int, message_id: int) -> None:
        k = self._key(chat_id, message_id)
        with self._lock:
            if k in self._msgs:
                del self._msgs[k]
                self._save_unlocked()


class ChatMembersStore:
    """Remembers non-bot members seen in each group/supergroup for clean /all pings across restarts."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        raw = read_json_safe(path, {"members": {}})
        members = raw.get("members") if isinstance(raw, dict) else {}
        self._members: Dict[str, Dict[str, Dict[str, Any]]] = members if isinstance(members, dict) else {}

    def _save_unlocked(self) -> None:
        write_atomic_json(self.path, {"members": self._members})

    def upsert_member(
        self,
        chat_id: int,
        user_id: int,
        username: Optional[str] = None,
        first_name: Optional[str] = None,
        is_bot: bool = False,
    ) -> bool:
        if is_bot or not user_id:
            return False
        ckey = str(chat_id)
        ukey = str(user_id)
        now = int(time.time())
        with self._lock:
            chat_map = self._members.setdefault(ckey, {})
            existing = chat_map.get(ukey)
            new_uname = username or (existing.get("username") if existing else None)
            new_fname = first_name or (existing.get("first_name") if existing else "")
            changed = (
                existing is None
                or existing.get("username") != new_uname
                or existing.get("first_name") != new_fname
            )
            chat_map[ukey] = {
                "user_id": int(user_id),
                "username": new_uname,
                "first_name": new_fname,
                "updated_at": now,
            }
            if changed:
                self._save_unlocked()
            return changed

    def remove_member(self, chat_id: int, user_id: int) -> bool:
        ckey = str(chat_id)
        ukey = str(user_id)
        with self._lock:
            chat_map = self._members.get(ckey)
            if not chat_map or ukey not in chat_map:
                return False
            del chat_map[ukey]
            self._save_unlocked()
            return True

    def migrate_chat_id(self, old_chat_id: int, new_chat_id: int) -> None:
        old_key = str(old_chat_id)
        new_key = str(new_chat_id)
        with self._lock:
            old_map = self._members.pop(old_key, None)
            if not old_map:
                return
            dst = self._members.setdefault(new_key, {})
            dst.update(old_map)
            self._save_unlocked()

    def list_members(self, chat_id: int, exclude_user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        ckey = str(chat_id)
        with self._lock:
            chat_map = self._members.get(ckey) or {}
            out = [
                dict(rec)
                for rec in chat_map.values()
                if exclude_user_id is None or int(rec.get("user_id", 0)) != int(exclude_user_id)
            ]
        out.sort(key=lambda r: int(r.get("user_id", 0)))
        return out


class BotSettingsStore:
    """Stores mutable creator settings (event notification photo file_id, update countdown timer)."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        raw = read_json_safe(path, {})
        self._data: Dict[str, Any] = raw if isinstance(raw, dict) else {}

    def _save_unlocked(self) -> None:
        write_atomic_json(self.path, self._data)

    def get_event_photo(self) -> Optional[str]:
        with self._lock:
            val = self._data.get("event_photo_file_id")
            return str(val).strip() if val else None

    def set_event_photo(self, file_id: Optional[str]) -> None:
        with self._lock:
            if file_id and str(file_id).strip():
                self._data["event_photo_file_id"] = str(file_id).strip()
            else:
                self._data.pop("event_photo_file_id", None)
            self._data["updated_at"] = int(time.time())
            self._save_unlocked()

    def get_update_timer(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            ts = int(self._data.get("update_end_time") or 0)
            if ts <= 0:
                return None
            return {
                "end_time": ts,
                "title": str(self._data.get("update_title") or "").strip(),
                "source": "manual",
            }

    def set_update_timer(self, end_time: int, title: str = "") -> None:
        with self._lock:
            if int(end_time) > 0:
                self._data["update_end_time"] = int(end_time)
                self._data["update_title"] = str(title or "").strip()[:80]
            else:
                self._data.pop("update_end_time", None)
                self._data.pop("update_title", None)
            self._data["updated_at"] = int(time.time())
            self._save_unlocked()

    def clear_update_timer(self) -> None:
        self.set_update_timer(0, "")

    def get_last_daily_game_date(self) -> str:
        with self._lock:
            return str(self._data.get("last_daily_game_date") or "").strip()

    def set_last_daily_game_date(self, date_str: str) -> None:
        with self._lock:
            self._data["last_daily_game_date"] = str(date_str or "").strip()
            self._data["updated_at"] = int(time.time())
            self._save_unlocked()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._data)


