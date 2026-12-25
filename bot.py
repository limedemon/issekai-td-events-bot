"""Issekai Tower Defense — Global Events Telegram Broadcaster Bot with Live Countdown Timer.

Automatically posts compact bold Global Event notifications (Luck / Coins / XP) with custom
Telegram emojis and a live self-updating countdown timer (`editMessageText`) to EVERY
Telegram group, supergroup, and channel (ТГК) where the bot has write permissions.
"""
from __future__ import annotations

import html
import json
import logging
import math
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

import requests

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from events_monitor import GlobalEventTracker, RobloxDataStoreClient, RobloxGameStatsClient
from formatter import (
    EMOJI_FIRE_ID,
    EVENT_META,
    build_admin_panel_keyboard,
    build_play_keyboard,
    fmt_countdown_ru,
    format_admin_panel_text,
    format_event_post,
    format_player_dashboard,
    format_status_message,
    parse_update_timer_input,
    tg_emoji,
)
from storage import (
    ActiveMessagesStore,
    BotSettingsStore,
    ChatMembersStore,
    EventStateStore,
    TargetStore,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DATA_DIR = os.path.join(BASE_DIR, "data")
TARGETS_PATH = os.path.join(DATA_DIR, "targets.json")
STATE_PATH = os.path.join(DATA_DIR, "event_state.json")
ACTIVE_MSGS_PATH = os.path.join(DATA_DIR, "active_messages.json")
MEMBERS_PATH = os.path.join(DATA_DIR, "members.json")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")

PING_CHUNK_SIZE = 5  # Telegram notifies up to 5 mentioned users per single message
MSK_TZ = timezone(timedelta(hours=3))
DAILY_GAME_HOUR_MSK = 9
DAILY_GAME_MINUTE_MSK = 0
DAILY_GAME_WINDOW_SEC = 300  # 5-minute catch-up window after 09:00 MSK (never fires late in the day!)
PING_COOLDOWN_SEC = 30
INVISIBLE_MENTION_CHAR = "\u2060"  # Word Joiner: zero visual clutter, real Telegram ping!

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("issekai_events_bot")


def _parse_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if val is None or val == "":
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on", "y")


def _parse_csv_list(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        return [p.strip() for p in raw.split(",") if p.strip()]
    return []


def _parse_int_set(raw: Any) -> List[int]:
    out: List[int] = []
    for item in _parse_csv_list(raw):
        try:
            out.append(int(item))
        except ValueError:
            pass
    return out


def load_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "bot_token": "",
        "roblox_api_key": "",
        "roblox_universe_id": "10780064076",
        "roblox_datastore_name": "IssekaiTD_GlobalEvents_v1",
        "game_url": "https://www.roblox.com/games/75491047518678",
        "poll_interval_sec": 15,
        "timer_min_interval_sec": 5,
        "use_custom_emoji": True,
        "admin_user_ids": [],
        "extra_chat_ids": [],
        "announce_on_startup": True,
        "enable_weekend_schedule": True,
        "push_token": "",
        "listen_host": "0.0.0.0",
        "port": 0,
        "tz_offset_hours": 3,
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception as e:
            log.warning("Failed to read config.json: %s", e)

    env_str_map = {
        "BOT_TOKEN": "bot_token",
        "ROBLOX_API_KEY": "roblox_api_key",
        "ROBLOX_UNIVERSE_ID": "roblox_universe_id",
        "ROBLOX_DATASTORE_NAME": "roblox_datastore_name",
        "GAME_URL": "game_url",
        "PUSH_TOKEN": "push_token",
        "LISTEN_HOST": "listen_host",
    }
    for env_k, cfg_k in env_str_map.items():
        if os.environ.get(env_k):
            cfg[cfg_k] = os.environ[env_k].strip()

    if os.environ.get("POLL_INTERVAL_SEC"):
        try:
            cfg["poll_interval_sec"] = max(10, int(os.environ["POLL_INTERVAL_SEC"]))
        except ValueError:
            pass
    if os.environ.get("TIMER_MIN_INTERVAL_SEC"):
        try:
            cfg["timer_min_interval_sec"] = max(4, int(os.environ["TIMER_MIN_INTERVAL_SEC"]))
        except ValueError:
            pass
    if os.environ.get("PORT"):
        try:
            cfg["port"] = int(os.environ["PORT"])
        except ValueError:
            pass
    if os.environ.get("TZ_OFFSET_HOURS"):
        try:
            cfg["tz_offset_hours"] = max(-12, min(14, int(os.environ["TZ_OFFSET_HOURS"])))
        except ValueError:
            pass
    if os.environ.get("ADMIN_USER_IDS") is not None and os.environ.get("ADMIN_USER_IDS") != "":
        cfg["admin_user_ids"] = _parse_int_set(os.environ["ADMIN_USER_IDS"])
    else:
        cfg["admin_user_ids"] = _parse_int_set(cfg.get("admin_user_ids"))

    if os.environ.get("EXTRA_CHAT_IDS") is not None and os.environ.get("EXTRA_CHAT_IDS") != "":
        cfg["extra_chat_ids"] = _parse_csv_list(os.environ["EXTRA_CHAT_IDS"])
    else:
        cfg["extra_chat_ids"] = _parse_csv_list(cfg.get("extra_chat_ids"))

    for env_b, cfg_b, default_b in (
        ("USE_CUSTOM_EMOJI", "use_custom_emoji", True),
        ("ANNOUNCE_ON_STARTUP", "announce_on_startup", True),
        ("ENABLE_WEEKEND_SCHEDULE", "enable_weekend_schedule", True),
    ):
        if env_b in os.environ:
            cfg[cfg_b] = _parse_bool(os.environ[env_b], default_b)
        else:
            cfg[cfg_b] = _parse_bool(cfg.get(cfg_b), default_b)

    return cfg


def member_can_write(chat_type: str, member: Dict[str, Any]) -> Tuple[bool, str]:
    """Determines whether the bot is allowed to send messages/posts in a given chat."""
    status = str(member.get("status", ""))
    if chat_type == "channel":
        if status == "administrator":
            can_post = member.get("can_post_messages", True)
            if can_post:
                return True, "channel_admin"
            return False, "channel_no_post_rights"
        return False, f"channel_status_{status}"

    if chat_type in ("group", "supergroup"):
        if status in ("administrator", "creator", "member"):
            return True, f"group_{status}"
        if status == "restricted":
            if member.get("can_send_messages", False):
                return True, "group_restricted_can_send"
            return False, "group_restricted_muted"
        return False, f"group_status_{status}"

    return False, f"unsupported_type_{chat_type}"


def compute_adaptive_edit_interval(active_msg_count: int, remaining_sec: int, min_interval: int = 5) -> float:
    """Computes the fastest safe editMessageText interval without hitting Telegram 429 flood limits:
    - Telegram per-chat edit limit is ~20 edits/min (1 edit every 3s), global limit is 30 req/s.
    - Keeps per-chat edits <= 12/min (every 5s) and global edits <= 10/s even with 100+ groups/channels!
    """
    base = max(4, int(min_interval))
    if remaining_sec > 3600:
        # >1 hour left: 10s ticks feel super smooth while cutting API load in half
        per_chat = max(base, 10)
    elif remaining_sec > 300:
        # 5 min .. 1 hour left: 5s ticks
        per_chat = max(base, 5)
    else:
        # Final 5 minutes: fastest safe interval (5s default, 4s min)
        per_chat = base

    # Global throughput guard: keep <= 10 edits/sec across ALL active messages
    global_guard = math.ceil(max(1, active_msg_count) / 10.0)
    return float(max(per_chat, global_guard))


def build_invisible_ping_chunks(user_ids: List[int], chunk_size: int = PING_CHUNK_SIZE) -> List[str]:
    """Splits user IDs into Telegram-safe batches (<=5 per message) of zero-width HTML mention links."""
    size = max(1, int(chunk_size))
    deduped: List[int] = []
    seen = set()
    for raw_uid in user_ids:
        uid = int(raw_uid)
        if uid > 0 and uid not in seen:
            seen.add(uid)
            deduped.append(uid)
    chunks: List[str] = []
    for i in range(0, len(deduped), size):
        batch = deduped[i : i + size]
        chunks.append("".join(f'<a href="tg://user?id={u}">{INVISIBLE_MENTION_CHAR}</a>' for u in batch))
    return chunks


def _is_custom_emoji_error(res: Dict[str, Any]) -> bool:
    if int(res.get("error_code") or 0) != 400:
        return False
    low = str(res.get("description") or "").lower()
    return any(
        tok in low
        for tok in (
            "custom emoji",
            "emoji_id",
            "tg-emoji",
            "icon_custom_emoji",
            "button_icon",
            "button_style",
            "style",
            "document_invalid",
        )
    )


class TelegramClient:
    """Lightweight resilient Telegram Bot API wrapper with automatic custom-emoji fallback."""

    def __init__(self, token: str, use_custom_emoji: bool = True) -> None:
        self.token = token.strip()
        self.base_url = f"https://api.telegram.org/bot{self.token}"
        self._session = requests.Session()
        self.bot_id: Optional[int] = None
        self.bot_username: str = ""
        self.custom_emoji_text_ok: bool = bool(use_custom_emoji)
        self.custom_emoji_btn_ok: bool = bool(use_custom_emoji)

    def call(
        self, method: str, payload: Optional[Dict[str, Any]] = None, timeout: int = 30
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/{method}"
        try:
            r = self._session.post(url, json=payload or {}, timeout=timeout)
            data = r.json()
            if not isinstance(data, dict):
                return {"ok": False, "error_code": r.status_code, "description": r.text[:200]}
            return data
        except Exception as e:
            return {"ok": False, "error_code": -1, "description": str(e)}

    def get_me(self) -> Dict[str, Any]:
        res = self.call("getMe", timeout=15)
        if res.get("ok") and isinstance(res.get("result"), dict):
            me = res["result"]
            self.bot_id = int(me["id"])
            self.bot_username = str(me.get("username", ""))
        return res

    def get_updates(self, offset: int, timeout: int = 25) -> List[Dict[str, Any]]:
        res = self.call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": ["message", "channel_post", "my_chat_member", "chat_member", "callback_query"],
            },
            timeout=timeout + 10,
        )
        if res.get("ok") and isinstance(res.get("result"), list):
            return res["result"]
        if res.get("error_code") == 409:
            log.error("409 Conflict: Another bot instance is already running with this BOT_TOKEN!")
            time.sleep(5)
        elif not res.get("ok"):
            log.warning("getUpdates error: %s", res.get("description"))
            time.sleep(2)
        return []

    def send_html(
        self,
        chat_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        disable_preview: bool = True,
        fallback_text: Optional[str] = None,
        fallback_markup: Optional[Dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
        message_thread_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": disable_preview,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if reply_to_message_id:
            payload["reply_to_message_id"] = int(reply_to_message_id)
            payload["allow_sending_without_reply"] = True
        if message_thread_id:
            payload["message_thread_id"] = int(message_thread_id)

        for attempt in range(3):
            res = self.call("sendMessage", payload, timeout=20)
            if res.get("ok"):
                return res
            code = int(res.get("error_code") or 0)
            if code == 429:
                retry_after = int(((res.get("parameters") or {}).get("retry_after")) or 2)
                log.warning("Telegram 429 on sendMessage chat %s, sleeping %ss", chat_id, retry_after)
                time.sleep(min(retry_after + 0.5, 30.0))
                continue
            if _is_custom_emoji_error(res):
                # Fall back to standard emoji for THIS message/chat without globally disabling custom emojis in other chats!
                changed = False
                if fallback_markup is not None and payload.get("reply_markup") != fallback_markup:
                    payload["reply_markup"] = fallback_markup
                    changed = True
                if fallback_text is not None and payload.get("text") != fallback_text:
                    payload["text"] = fallback_text
                    changed = True
                if changed:
                    log.warning("Custom emoji rejected on chat %s (%s); falling back for this message only.", chat_id, res.get("description"))
                    continue
            return res
        return {"ok": False, "error_code": 429, "description": "Rate limit exceeded"}

    def send_photo(
        self,
        chat_id: int,
        photo: str,
        caption: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        fallback_caption: Optional[str] = None,
        fallback_markup: Optional[Dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
        message_thread_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "photo": photo,
            "caption": caption,
            "parse_mode": "HTML",
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if reply_to_message_id:
            payload["reply_to_message_id"] = int(reply_to_message_id)
            payload["allow_sending_without_reply"] = True
        if message_thread_id:
            payload["message_thread_id"] = int(message_thread_id)

        for _ in range(3):
            res = self.call("sendPhoto", payload, timeout=25)
            if res.get("ok"):
                return res
            code = int(res.get("error_code") or 0)
            if code == 429:
                retry_after = int(((res.get("parameters") or {}).get("retry_after")) or 2)
                log.warning("Telegram 429 on sendPhoto chat %s, sleeping %ss", chat_id, retry_after)
                time.sleep(min(retry_after + 0.5, 30.0))
                continue
            if _is_custom_emoji_error(res):
                changed = False
                if fallback_markup is not None and payload.get("reply_markup") != fallback_markup:
                    payload["reply_markup"] = fallback_markup
                    changed = True
                if fallback_caption is not None and payload.get("caption") != fallback_caption:
                    payload["caption"] = fallback_caption
                    changed = True
                if changed:
                    log.warning("Custom emoji rejected on sendPhoto chat %s (%s); falling back for this message only.", chat_id, res.get("description"))
                    continue
            return res
        return {"ok": False, "error_code": 429, "description": "Rate limit exceeded"}

    def edit_html(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        disable_preview: bool = True,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": disable_preview,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageText", payload, timeout=15)

    def edit_caption(
        self,
        chat_id: int,
        message_id: int,
        caption: str,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "caption": caption,
            "parse_mode": "HTML",
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageCaption", payload, timeout=15)

    def answer_callback_query(
        self, callback_query_id: str, text: Optional[str] = None, show_alert: bool = False
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:190]
        if show_alert:
            payload["show_alert"] = True
        return self.call("answerCallbackQuery", payload, timeout=10)

    def delete_message(self, chat_id: int, message_id: int) -> Dict[str, Any]:
        return self.call("deleteMessage", {"chat_id": chat_id, "message_id": int(message_id)}, timeout=10)

    def get_chat_administrators(self, chat_id: int) -> List[Dict[str, Any]]:
        res = self.call("getChatAdministrators", {"chat_id": chat_id}, timeout=12)
        if res.get("ok") and isinstance(res.get("result"), list):
            return res["result"]
        return []

    def set_my_commands(
        self, commands: List[Dict[str, str]], scope: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"commands": commands}
        if scope:
            payload["scope"] = scope
        return self.call("setMyCommands", payload, timeout=12)


TELEGRAM_SYSTEM_USER_IDS = {777000, 1087968824, 136817688}

DEFAULT_BOT_COMMANDS = [
    {"command": "game", "description": "Карточка игры: онлайн, эвенты и обновы"},
    {"command": "status", "description": "Показать активные эвенты"},
    {"command": "start", "description": "О боте и список команд"},
]

GROUP_MEMBER_COMMANDS = [
    {"command": "game", "description": "Карточка игры: онлайн, эвенты и обновы"},
    {"command": "status", "description": "Показать активные эвенты"},
]

GROUP_ADMIN_COMMANDS = [
    {"command": "game", "description": "Карточка игры: онлайн, эвенты и обновы"},
    {"command": "status", "description": "Показать активные эвенты"},
    {"command": "all", "description": "Тихо позвать всех участников чата"},
    {"command": "mute", "description": "Отключить рассылку эвентов в чате"},
    {"command": "unmute", "description": "Включить рассылку эвентов в чате"},
]


class EventBroadcasterBot:
    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg
        self.tg = TelegramClient(cfg["bot_token"], use_custom_emoji=bool(cfg.get("use_custom_emoji", True)))
        self.targets = TargetStore(TARGETS_PATH)
        self.state_store = EventStateStore(STATE_PATH)
        self.active_msgs = ActiveMessagesStore(ACTIVE_MSGS_PATH)
        self.members = ChatMembersStore(MEMBERS_PATH)
        self.settings = BotSettingsStore(SETTINGS_PATH)
        self._last_ping_at: Dict[int, float] = {}
        self._admin_pending_action: Dict[int, str] = {}
        self.ds_client = RobloxDataStoreClient(
            api_key=cfg["roblox_api_key"],
            universe_id=cfg["roblox_universe_id"],
            datastore_name=cfg["roblox_datastore_name"],
        )
        self.game_stats = RobloxGameStatsClient(universe_id=cfg["roblox_universe_id"])
        self.tracker = GlobalEventTracker(
            state_store=self.state_store,
            ds_client=self.ds_client,
            enable_weekend_schedule=bool(cfg["enable_weekend_schedule"]),
            announce_on_startup=bool(cfg["announce_on_startup"]),
        )
        self.admin_ids = set(cfg.get("admin_user_ids") or [])
        self.game_url = str(cfg.get("game_url") or "")
        self.tz_offset_hours = int(cfg.get("tz_offset_hours") or 3)
        self.timer_min_interval = max(4, int(cfg.get("timer_min_interval_sec") or 5))
        self._stop = threading.Event()
        self._broadcast_lock = threading.Lock()

    def is_admin_user(self, user_id: Optional[int]) -> bool:
        return user_id is not None and bool(self.admin_ids) and int(user_id) in self.admin_ids

    def is_chat_admin(
        self, chat_id: int, user_id: Optional[int], msg: Optional[Dict[str, Any]] = None
    ) -> bool:
        if isinstance(msg, dict):
            sender_chat = msg.get("sender_chat")
            if isinstance(sender_chat, dict) and "id" in sender_chat:
                sc_id = int(sender_chat["id"])
                # Anonymous admin posting on behalf of this group itself
                if sc_id == int(chat_id):
                    return True
                # Channel admin posting in the linked discussion group as the linked channel
                if sender_chat.get("type") == "channel":
                    chat_res = self.tg.call("getChat", {"chat_id": chat_id}, timeout=10)
                    if chat_res.get("ok") and isinstance(chat_res.get("result"), dict):
                        linked_id = chat_res["result"].get("linked_chat_id")
                        if linked_id is not None and int(linked_id) == sc_id:
                            return True
        if user_id is None:
            return False
        if self.is_admin_user(user_id):
            return True
        res = self.tg.call("getChatMember", {"chat_id": chat_id, "user_id": user_id}, timeout=10)
        if res.get("ok") and isinstance(res.get("result"), dict):
            return res["result"].get("status") in ("administrator", "creator")
        return False

    def setup_bot_commands(self) -> None:
        """Registers Telegram quick-command menus (for all group members, group admins, and private chats)."""
        scopes = [
            ({"type": "default"}, DEFAULT_BOT_COMMANDS),
            ({"type": "all_private_chats"}, DEFAULT_BOT_COMMANDS),
            ({"type": "all_group_chats"}, GROUP_MEMBER_COMMANDS),
            ({"type": "all_chat_administrators"}, GROUP_ADMIN_COMMANDS),
        ]
        for scope, cmds in scopes:
            res = self.tg.set_my_commands(cmds, scope=scope)
            if not res.get("ok"):
                log.warning("setMyCommands failed for scope %s: %s", scope.get("type"), res.get("description"))
            else:
                log.info("Registered %d quick command(s) for scope=%s", len(cmds), scope.get("type"))

    def verify_and_register_chat(self, chat_ref: Any, follow_linked: bool = True) -> Optional[Dict[str, Any]]:
        if not self.tg.bot_id:
            return None
        chat_res = self.tg.call("getChat", {"chat_id": chat_ref}, timeout=12)
        if not chat_res.get("ok") or not isinstance(chat_res.get("result"), dict):
            if isinstance(chat_ref, int):
                self.targets.mark_unavailable(chat_ref, str(chat_res.get("description", "getChat_failed")))
            log.warning("Could not resolve chat %s: %s", chat_ref, chat_res.get("description"))
            return None

        chat = chat_res["result"]
        cid = int(chat["id"])
        ctype = str(chat.get("type", ""))
        if ctype not in ("group", "supergroup", "channel"):
            return None

        title = str(chat.get("title") or chat.get("username") or cid)
        username = chat.get("username")
        mem_res = self.tg.call("getChatMember", {"chat_id": cid, "user_id": self.tg.bot_id}, timeout=12)
        if not mem_res.get("ok") or not isinstance(mem_res.get("result"), dict):
            self.targets.mark_unavailable(cid, str(mem_res.get("description", "getChatMember_failed")))
            return None

        member = mem_res["result"]
        can_write, reason = member_can_write(ctype, member)
        rec = self.targets.upsert_chat(
            chat_id=cid,
            chat_type=ctype,
            title=title,
            username=username,
            can_write=can_write,
            status=str(member.get("status", "")),
            reason=reason,
        )
        log.info("Verified %s '%s' (%s): can_write=%s (%s)", ctype, title, cid, can_write, reason)

        # Auto-discover linked discussion group (for channels) OR parent channel (for discussion groups)!
        linked_id = chat.get("linked_chat_id")
        if follow_linked and linked_id:
            try:
                linked_int = int(linked_id)
                if linked_int != cid:
                    log.info("Auto-discovering linked_chat_id=%s for '%s' (%s)", linked_int, title, cid)
                    self.verify_and_register_chat(linked_int, follow_linked=False)
            except (TypeError, ValueError):
                pass
        return rec

    def sync_all_known_chats(self) -> None:
        for ref in self.cfg.get("extra_chat_ids") or []:
            parsed_ref: Any = ref
            try:
                parsed_ref = int(ref)
            except ValueError:
                pass
            self.verify_and_register_chat(parsed_ref)
            time.sleep(0.05)

        for rec in self.targets.list_all():
            self.verify_and_register_chat(int(rec["chat_id"]))
            time.sleep(0.05)

    def _get_effective_update_events(self, force_roblox: bool = False) -> List[Dict[str, Any]]:
        # Primary source: ALL active & upcoming Roblox Experience Events of the game!
        rbx_events = self.game_stats.get_roblox_events(force=force_roblox)
        if rbx_events:
            return rbx_events
        manual = self.settings.get_update_timer()
        return [manual] if manual else []

    def _get_effective_update_timer(self, force_roblox: bool = False) -> Optional[Dict[str, Any]]:
        events = self._get_effective_update_events(force_roblox=force_roblox)
        return events[0] if events else None

    def _get_effective_photo(self, force_roblox: bool = False) -> Optional[str]:
        """Auto-fetches the live Roblox game thumbnail; falls back to manual admin photo only if Roblox API fails."""
        getter = getattr(self.game_stats, "get_game_thumbnail_url", None)
        if callable(getter):
            live_url = getter(force=force_roblox)
            if live_url:
                return str(live_url)
        return self.settings.get_event_photo()

    def _send_player_dashboard(
        self,
        chat_id: int,
        force_stats: bool = False,
        message_thread_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        now_ts = int(time.time())
        stats = self.game_stats.get_online_stats(force=force_stats)
        online = stats.get("playing") if stats.get("ok") else None
        eff = self.tracker.get_effective_map(now_ts)
        upd_events = self._get_effective_update_events(force_roblox=force_stats)

        text = format_player_dashboard(online, eff, now_ts, upd_events, use_custom_emoji=self.tg.custom_emoji_text_ok)
        fb_text = format_player_dashboard(online, eff, now_ts, upd_events, use_custom_emoji=False)
        kb = build_play_keyboard(
            self.game_url,
            use_custom_emoji=self.tg.custom_emoji_btn_ok,
            include_refresh=True,
            play_label="Играть",
        )
        fb_kb = build_play_keyboard(
            self.game_url,
            use_custom_emoji=False,
            include_refresh=True,
            play_label="Играть",
        )

        photo_id = self._get_effective_photo(force_roblox=force_stats)
        if photo_id:
            res = self.tg.send_photo(
                chat_id,
                photo_id,
                caption=text,
                reply_markup=kb,
                fallback_caption=fb_text,
                fallback_markup=fb_kb,
                message_thread_id=message_thread_id,
            )
            if res.get("ok"):
                return res
            log.warning("Player dashboard sendPhoto failed (%s), falling back to text", res.get("description"))

        return self.tg.send_html(
            chat_id,
            text,
            reply_markup=kb,
            fallback_text=fb_text,
            fallback_markup=fb_kb,
            message_thread_id=message_thread_id,
        )

    def _send_prepared_dashboard_to_chat(
        self,
        chat_id: int,
        text: str,
        fb_text: str,
        kb: Dict[str, Any],
        fb_kb: Dict[str, Any],
        photo_id: Optional[str],
    ) -> Dict[str, Any]:
        if photo_id:
            res = self.tg.send_photo(
                chat_id,
                photo_id,
                caption=text,
                reply_markup=kb,
                fallback_caption=fb_text,
                fallback_markup=fb_kb,
            )
            if res.get("ok"):
                return res
            code = int(res.get("error_code") or 0)
            desc = str(res.get("description") or "").lower()
            if not (code == 400 and any(tok in desc for tok in ("photo", "file", "media", "wrong remote", "caption"))):
                return res
            log.warning("Daily /game sendPhoto failed on %s (%s); falling back to text", chat_id, desc)

        return self.tg.send_html(
            chat_id,
            text,
            reply_markup=kb,
            fallback_text=fb_text,
            fallback_markup=fb_kb,
        )

    def broadcast_game_dashboard(self, force_stats: bool = True) -> Tuple[int, int]:
        """Broadcasts the /game player dashboard card to EVERY enabled group, supergroup, and channel (ТГК)."""
        sent_ok = 0
        failed = 0
        with self._broadcast_lock:
            targets = self.targets.get_broadcast_targets()
            if not targets:
                log.info("Daily /game broadcast skipped: no connected groups/channels yet.")
                return 0, 0

            now_ts = int(time.time())
            stats = self.game_stats.get_online_stats(force=force_stats)
            online = stats.get("playing") if stats.get("ok") else None
            eff = self.tracker.get_effective_map(now_ts)
            upd_events = self._get_effective_update_events(force_roblox=force_stats)

            text = format_player_dashboard(online, eff, now_ts, upd_events, use_custom_emoji=self.tg.custom_emoji_text_ok)
            fb_text = format_player_dashboard(online, eff, now_ts, upd_events, use_custom_emoji=False)
            kb = build_play_keyboard(
                self.game_url,
                use_custom_emoji=self.tg.custom_emoji_btn_ok,
                include_refresh=True,
                play_label="Играть",
            )
            fb_kb = build_play_keyboard(
                self.game_url,
                use_custom_emoji=False,
                include_refresh=True,
                play_label="Играть",
            )
            photo_id = self._get_effective_photo(force_roblox=force_stats)

            log.info("Broadcasting daily /game card to %d target(s)...", len(targets))
            for t in targets:
                cid = int(t["chat_id"])
                res = self._send_prepared_dashboard_to_chat(cid, text, fb_text, kb, fb_kb, photo_id)
                if res.get("ok"):
                    sent_ok += 1
                else:
                    params = res.get("parameters") or {}
                    migrated_to = params.get("migrate_to_chat_id")
                    if migrated_to:
                        new_cid = int(migrated_to)
                        log.info("Chat %s migrated to supergroup %s; retrying daily /game send", cid, new_cid)
                        self.targets.migrate_chat_id(cid, new_cid)
                        self.members.migrate_chat_id(cid, new_cid)
                        retry = self._send_prepared_dashboard_to_chat(new_cid, text, fb_text, kb, fb_kb, photo_id)
                        if retry.get("ok"):
                            sent_ok += 1
                            time.sleep(0.06)
                            continue
                    failed += 1
                    code = int(res.get("error_code") or 0)
                    desc = str(res.get("description") or "")
                    log.warning("Failed daily /game to '%s' (%s): [%s] %s", t.get("title"), cid, code, desc)
                    low = desc.lower()
                    if code in (400, 403) and any(
                        tok in low
                        for tok in (
                            "forbidden",
                            "kicked",
                            "chat not found",
                            "not enough rights",
                            "need administrator rights",
                            "not a member",
                            "deactivated",
                            "have no rights",
                        )
                    ):
                        self.targets.mark_unavailable(cid, desc[:120])
                time.sleep(0.06)
        log.info("Daily /game broadcast finished: ok=%d, failed=%d", sent_ok, failed)
        return sent_ok, failed

    @staticmethod
    def _should_fire_daily_game(now_msk: datetime, last_sent_date: str) -> Tuple[bool, str, float]:
        """Returns (should_send_now, today_str, seconds_until_next_check)."""
        today_str = now_msk.strftime("%Y-%m-%d")
        target_today = now_msk.replace(
            hour=DAILY_GAME_HOUR_MSK,
            minute=DAILY_GAME_MINUTE_MSK,
            second=0,
            microsecond=0,
        )
        delta_sec = (now_msk - target_today).total_seconds()
        if 0.0 <= delta_sec < DAILY_GAME_WINDOW_SEC and last_sent_date != today_str:
            return True, today_str, 0.0
        if delta_sec < 0.0:
            wait_sec = -delta_sec
        else:
            next_target = target_today + timedelta(days=1)
            wait_sec = (next_target - now_msk).total_seconds()
        return False, today_str, max(1.0, wait_sec)

    def _daily_game_broadcast_loop(self) -> None:
        log.info(
            "Daily /game scheduler started (every day at %02d:%02d MSK / UTC+3)",
            DAILY_GAME_HOUR_MSK,
            DAILY_GAME_MINUTE_MSK,
        )
        while not self._stop.is_set():
            try:
                now_msk = datetime.now(MSK_TZ)
                last_date = self.settings.get_last_daily_game_date()
                should_fire, today_str, wait_sec = self._should_fire_daily_game(now_msk, last_date)
                if should_fire:
                    # Mark date before sending so a mid-run restart never double-posts on the same day
                    self.settings.set_last_daily_game_date(today_str)
                    self.broadcast_game_dashboard(force_stats=True)
                    self._stop.wait(5.0)
                    continue
                self._stop.wait(min(wait_sec, 30.0))
            except Exception as exc:
                log.exception("Daily /game scheduler error: %s", exc)
                self._stop.wait(15.0)

    def _build_admin_panel(self, force_stats: bool = False) -> Tuple[str, Dict[str, Any]]:
        now_ts = int(time.time())
        stats = self.game_stats.get_online_stats(force=force_stats)
        online = stats.get("playing") if stats.get("ok") else None
        all_chats = self.targets.list_all()
        active_cnt = len(self.targets.get_broadcast_targets())
        live_cnt = len(self.active_msgs.list_all())
        has_photo = bool(self._get_effective_photo(force_roblox=False))
        manual_timer = self.settings.get_update_timer()
        effective_timer = self._get_effective_update_timer(force_roblox=force_stats)
        eff = self.tracker.get_effective_map(now_ts)

        txt = format_admin_panel_text(
            online_playing=online,
            active_targets_count=active_cnt,
            total_targets_count=len(all_chats),
            live_timers_count=live_cnt,
            has_photo=has_photo,
            active_map=eff,
            update_timer=effective_timer,
            now_ts=now_ts,
            use_custom_emoji=self.tg.custom_emoji_text_ok,
        )
        kb = build_admin_panel_keyboard(has_photo=has_photo, has_manual_timer=bool(manual_timer))
        return txt, kb

    def _send_admin_panel(self, chat_id: int, force_stats: bool = False) -> Dict[str, Any]:
        txt, kb = self._build_admin_panel(force_stats=force_stats)
        return self.tg.send_html(chat_id, txt, reply_markup=kb)

    def _format_chats_list_html(self) -> str:
        all_chats = self.targets.list_all()
        if not all_chats:
            return (
                "<b>📋 Подключённые чаты и ТГК</b>\n\n"
                "<blockquote>Пока ничего не подключено.\n"
                "Добавь бота в группу или админом в канал — либо просто <b>перешли сюда пост из ТГК</b>!</blockquote>"
            )
        rows: List[str] = []
        active_cnt = 0
        for rec in all_chats:
            is_on = bool(rec.get("enabled") and rec.get("can_write") and not rec.get("muted"))
            if is_on:
                active_cnt += 1
            badge = "🟢" if is_on else ("🔕" if rec.get("muted") else "🔴")
            kind_lbl = "ТГК" if rec.get("type") == "channel" else "Группа"
            title = html.escape(str(rec.get("title") or rec.get("chat_id")))
            uname = f" (@{html.escape(str(rec['username']))})" if rec.get("username") else ""
            rows.append(f"{badge} <b>[{kind_lbl}]</b> {title}{uname}\n<code>{rec['chat_id']}</code>")
        return "\n".join([
            f"<b>📋 Подключённые чаты и ТГК ({len(all_chats)})</b>",
            "",
            "<blockquote>" + "\n".join(rows) + "</blockquote>",
            "",
            f"Активных для рассылки: <b>{active_cnt}</b> · Живых таймеров: <b>{len(self.active_msgs.list_all())}</b>",
        ])

    def _send_event_to_chat(
        self,
        chat_id: int,
        kind: str,
        mult: float,
        end_time: int,
        now_ts: int,
        is_test: bool = False,
    ) -> Dict[str, Any]:
        text = format_event_post(kind, mult, end_time, now_ts, use_custom_emoji=self.tg.custom_emoji_text_ok)
        fb_text = format_event_post(kind, mult, end_time, now_ts, use_custom_emoji=False)
        markup = build_play_keyboard(self.game_url, use_custom_emoji=self.tg.custom_emoji_btn_ok)
        fb_markup = build_play_keyboard(self.game_url, use_custom_emoji=False)

        photo_id = self._get_effective_photo(force_roblox=False)
        used_photo = False
        res: Dict[str, Any] = {"ok": False}

        if photo_id:
            res = self.tg.send_photo(
                chat_id,
                photo_id,
                caption=text,
                reply_markup=markup,
                fallback_caption=fb_text,
                fallback_markup=fb_markup,
            )
            if res.get("ok"):
                used_photo = True
            else:
                code = int(res.get("error_code") or 0)
                desc = str(res.get("description") or "").lower()
                # Only fall back to text if the photo itself is rejected/invalid, not if chat is unreachable
                if code == 400 and any(tok in desc for tok in ("photo", "file", "media", "wrong remote", "caption")):
                    log.warning("Event sendPhoto failed on %s (%s); falling back to text post", chat_id, desc)
                    res = self.tg.send_html(
                        chat_id,
                        text,
                        reply_markup=markup,
                        fallback_text=fb_text,
                        fallback_markup=fb_markup,
                    )
        else:
            res = self.tg.send_html(
                chat_id,
                text,
                reply_markup=markup,
                fallback_text=fb_text,
                fallback_markup=fb_markup,
            )

        if res.get("ok") and isinstance(res.get("result"), dict):
            msg_id = int(res["result"]["message_id"])
            actual_text = format_event_post(kind, mult, end_time, now_ts, use_custom_emoji=self.tg.custom_emoji_text_ok)
            self.active_msgs.add_message(
                chat_id=chat_id,
                message_id=msg_id,
                kind=kind,
                mult=mult,
                end_time=end_time,
                last_text=actual_text,
                is_test=is_test,
                has_photo=used_photo,
            )
        return res

    def broadcast_event(self, kind: str, mult: float, end_time: int, now_ts: int, is_test: bool = False) -> Tuple[int, int]:
        """Broadcasts a live countdown event post to EVERY enabled group, supergroup, and channel (ТГК)."""
        sent_ok = 0
        failed = 0
        with self._broadcast_lock:
            targets = self.targets.get_broadcast_targets()
            if not targets:
                log.info("Broadcast skipped: no connected groups/channels yet.")
                return 0, 0
            log.info("Broadcasting %s x%g to %d target(s)...", kind, mult, len(targets))
            for t in targets:
                cid = int(t["chat_id"])
                res = self._send_event_to_chat(cid, kind, mult, end_time, now_ts, is_test=is_test)
                if res.get("ok"):
                    sent_ok += 1
                else:
                    params = res.get("parameters") or {}
                    migrated_to = params.get("migrate_to_chat_id")
                    if migrated_to:
                        new_cid = int(migrated_to)
                        log.info("Chat %s migrated to supergroup %s; retrying send", cid, new_cid)
                        self.targets.migrate_chat_id(cid, new_cid)
                        self.members.migrate_chat_id(cid, new_cid)
                        retry = self._send_event_to_chat(new_cid, kind, mult, end_time, now_ts, is_test=is_test)
                        if retry.get("ok"):
                            sent_ok += 1
                            time.sleep(0.06)
                            continue
                    failed += 1
                    code = int(res.get("error_code") or 0)
                    desc = str(res.get("description") or "")
                    log.warning("Failed sending to '%s' (%s): [%s] %s", t.get("title"), cid, code, desc)
                    low = desc.lower()
                    if code in (400, 403) and any(
                        tok in low
                        for tok in (
                            "forbidden",
                            "kicked",
                            "chat not found",
                            "not enough rights",
                            "need administrator rights",
                            "not a member",
                            "deactivated",
                            "have no rights",
                        )
                    ):
                        self.targets.mark_unavailable(cid, desc[:120])
                time.sleep(0.06)
        log.info("Broadcast finished (%s): ok=%d, failed=%d", kind, sent_ok, failed)
        return sent_ok, failed

    def handle_my_chat_member(self, upd: Dict[str, Any]) -> None:
        chat = upd.get("chat") or {}
        new_mem = upd.get("new_chat_member") or {}
        ctype = str(chat.get("type", ""))
        if ctype not in ("group", "supergroup", "channel"):
            return
        cid = int(chat["id"])
        title = str(chat.get("title") or chat.get("username") or cid)
        username = chat.get("username")
        can_write, reason = member_can_write(ctype, new_mem)
        self.targets.upsert_chat(
            chat_id=cid,
            chat_type=ctype,
            title=title,
            username=username,
            can_write=can_write,
            status=str(new_mem.get("status", "")),
            reason=reason,
        )
        log.info(
            "my_chat_member update: %s '%s' (%s) -> status=%s can_write=%s (%s)",
            ctype,
            title,
            cid,
            new_mem.get("status"),
            can_write,
            reason,
        )
        # Also auto-discover linked discussion group / parent channel right away!
        if can_write:
            self.verify_and_register_chat(cid, follow_linked=True)
        old_status = str((upd.get("old_chat_member") or {}).get("status", ""))
        if ctype in ("group", "supergroup") and can_write and old_status in ("left", "kicked", ""):
            self.tg.send_html(
                cid,
                "<b>✅ Бот глобальных эвентов Issekai Tower Defense подключён!</b>\n"
                "<b>Команды: /status — текущие эвенты, /mute — пауза.</b>",
                reply_markup=build_play_keyboard(self.game_url, self.tg.custom_emoji_btn_ok),
                fallback_markup=build_play_keyboard(self.game_url, False),
            )

    def _record_user_obj(self, chat_id: int, user_obj: Any) -> None:
        if not isinstance(user_obj, dict) or "id" not in user_obj:
            return
        uid = int(user_obj["id"])
        if user_obj.get("is_bot") or uid in TELEGRAM_SYSTEM_USER_IDS:
            return
        self.members.upsert_member(
            chat_id=chat_id,
            user_id=uid,
            username=user_obj.get("username"),
            first_name=user_obj.get("first_name"),
            is_bot=False,
        )

    def sync_group_admins(self, chat_id: int) -> None:
        for item in self.tg.get_chat_administrators(chat_id):
            if isinstance(item, dict):
                self._record_user_obj(chat_id, item.get("user"))

    def handle_chat_member(self, upd: Dict[str, Any]) -> None:
        chat = upd.get("chat") or {}
        if chat.get("type") not in ("group", "supergroup"):
            return
        cid = int(chat.get("id", 0))
        if not cid:
            return
        new_mem = upd.get("new_chat_member") or {}
        user_obj = new_mem.get("user")
        status = str(new_mem.get("status", ""))
        if not isinstance(user_obj, dict) or "id" not in user_obj or user_obj.get("is_bot"):
            return
        if status in ("left", "kicked"):
            self.members.remove_member(cid, int(user_obj["id"]))
        else:
            self._record_user_obj(cid, user_obj)

    def handle_all_ping(self, cid: int, uid: Optional[int], msg: Dict[str, Any], raw_text: str) -> None:
        thread_id = int(msg["message_thread_id"]) if msg.get("is_topic_message") and msg.get("message_thread_id") else None
        if not self.is_chat_admin(cid, uid, msg=msg):
            res = self.tg.send_html(
                cid,
                "<b>⛔ Только администраторы группы могут использовать /all.</b>",
                message_thread_id=thread_id,
            )
            if res.get("ok") and isinstance(res.get("result"), dict):
                warn_mid = int(res["result"]["message_id"])
                threading.Timer(6.0, lambda: self.tg.delete_message(cid, warn_mid)).start()
            return

        now = time.time()
        elapsed = now - self._last_ping_at.get(cid, 0.0)
        if elapsed < PING_COOLDOWN_SEC:
            left = max(1, int(math.ceil(PING_COOLDOWN_SEC - elapsed)))
            res = self.tg.send_html(
                cid,
                f"<b>⏳ Подождите {left} сек. перед следующим /all.</b>",
                message_thread_id=thread_id,
            )
            if res.get("ok") and isinstance(res.get("result"), dict):
                warn_mid = int(res["result"]["message_id"])
                threading.Timer(5.0, lambda: self.tg.delete_message(cid, warn_mid)).start()
            return
        self._last_ping_at[cid] = now

        # Sync all current admins so even silent admins are guaranteed to get pinged
        self.sync_group_admins(cid)
        exclude_uid = None if (uid in TELEGRAM_SYSTEM_USER_IDS) else uid
        known = self.members.list_members(cid, exclude_user_id=exclude_uid)
        user_ids = [int(m["user_id"]) for m in known]
        chunks = build_invisible_ping_chunks(user_ids, PING_CHUNK_SIZE)
        log.info("/all invoked in chat %s by uid=%s -> %d target(s) in %d chunk(s)", cid, uid, len(user_ids), len(chunks))

        # Extract custom announcement text right after `/all[@bot]` (preserves newlines!)
        parts = raw_text.split(None, 1)
        custom_note = parts[1].strip() if len(parts) > 1 else ""

        sender_chat = msg.get("sender_chat") if isinstance(msg.get("sender_chat"), dict) else None
        sender = msg.get("from") or {}
        if sender_chat:
            caller_lbl = html.escape(str(sender_chat.get("title") or "Админ"))
        elif sender.get("username"):
            caller_lbl = f"@{html.escape(str(sender['username']))}"
        else:
            caller_lbl = html.escape(str(sender.get("first_name") or "Админ"))

        reply_to_id: Optional[int] = None
        reply_msg = msg.get("reply_to_message")
        if isinstance(reply_msg, dict) and "message_id" in reply_msg:
            reply_to_id = int(reply_msg["message_id"])

        # Remove the /all trigger message cleanly (if bot has delete rights) so only 1 clean message stays!
        trigger_mid = msg.get("message_id")
        if trigger_mid:
            self.tg.delete_message(cid, int(trigger_mid))

        if not chunks:
            self.tg.send_html(
                cid,
                "<b>📢 Общий сбор!</b>\n<i>Пока в базе нет других участников — бот автоматически запоминает всех, кто пишет в чат или является админом.</i>",
                reply_to_message_id=reply_to_id,
                message_thread_id=thread_id,
            )
            return

        fire_em = tg_emoji(EMOJI_FIRE_ID, "📢", self.tg.custom_emoji_text_ok)
        if custom_note:
            header = f"<b>{fire_em} Общий сбор</b> <i>({caller_lbl})</i>\n<blockquote>{html.escape(custom_note)}</blockquote>"
            fb_header = f"<b>📢 Общий сбор</b> <i>({caller_lbl})</i>\n<blockquote>{html.escape(custom_note)}</blockquote>"
        else:
            header = f"<b>{fire_em} Общий сбор!</b> <i>({caller_lbl})</i>"
            fb_header = f"<b>📢 Общий сбор!</b> <i>({caller_lbl})</i>"

        # 1st batch of invisible mentions goes directly into the single clean visible announcement!
        main_text = f"{header}{chunks[0]}"
        fb_main = f"{fb_header}{chunks[0]}"
        self.tg.send_html(
            cid,
            main_text,
            fallback_text=fb_main,
            reply_to_message_id=reply_to_id,
            message_thread_id=thread_id,
        )

        # Extra batches (>5 members): send tiny ping carriers and auto-delete them right away so chat stays 100% clean!
        if len(chunks) > 1:
            def _dispatch_extra_batches(extra_chunks: List[str]) -> None:
                sent_ids: List[int] = []
                for ch in extra_chunks:
                    res = self.tg.send_html(cid, f"<b>🔔</b>{ch}", message_thread_id=thread_id)
                    if res.get("ok") and isinstance(res.get("result"), dict):
                        sent_ids.append(int(res["result"]["message_id"]))
                    time.sleep(0.18)
                time.sleep(1.2)
                for mid in sent_ids:
                    self.tg.delete_message(cid, mid)
                    time.sleep(0.08)

            threading.Thread(target=_dispatch_extra_batches, args=(chunks[1:],), daemon=True, name="all-ping").start()

    def handle_passive_discovery(self, chat: Dict[str, Any]) -> None:
        ctype = str(chat.get("type", ""))
        if ctype not in ("group", "supergroup", "channel"):
            return
        cid = int(chat["id"])
        existing = self.targets.get(cid)
        if existing is None or not existing.get("enabled"):
            self.verify_and_register_chat(cid)

    def handle_message(self, msg: Dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        cid = int(chat.get("id", 0))
        ctype = str(chat.get("type", ""))
        user = msg.get("from") or {}
        uid = int(user["id"]) if "id" in user else None

        if ctype in ("group", "supergroup"):
            self.handle_passive_discovery(chat)
            self._record_user_obj(cid, user)
            reply_msg = msg.get("reply_to_message")
            if isinstance(reply_msg, dict):
                self._record_user_obj(cid, reply_msg.get("from"))
            for new_u in msg.get("new_chat_members") or []:
                self._record_user_obj(cid, new_u)
            left_u = msg.get("left_chat_member")
            if isinstance(left_u, dict) and "id" in left_u and not left_u.get("is_bot"):
                self.members.remove_member(cid, int(left_u["id"]))

        # Private chat: creator admin panel + pending input flows OR player live dashboard card!
        if ctype == "private":
            fwd_chat: Optional[Dict[str, Any]] = None
            fwd_origin = msg.get("forward_origin")
            if isinstance(fwd_origin, dict) and isinstance(fwd_origin.get("chat"), dict):
                fwd_chat = fwd_origin["chat"]
            elif isinstance(msg.get("forward_from_chat"), dict):
                fwd_chat = msg["forward_from_chat"]

            if fwd_chat and fwd_chat.get("type") in ("channel", "group", "supergroup"):
                if not self.admin_ids or self.is_admin_user(uid):
                    fcid = int(fwd_chat["id"])
                    ftitle = html.escape(str(fwd_chat.get("title") or fcid))
                    rec = self.verify_and_register_chat(fcid, follow_linked=True)
                    if rec and rec.get("can_write"):
                        total_on = len(self.targets.get_broadcast_targets())
                        self.tg.send_html(
                            cid,
                            f"<b>✅ Подключено: {ftitle} (<code>{fcid}</code>)</b>\n"
                            f"<i>Привязанная группа/канал тоже проверена автоматически!</i>\n"
                            f"<b>Всего активных чатов/ТГК: {total_on}</b>",
                            reply_markup={"inline_keyboard": [[{"text": "👑 Админ-панель", "callback_data": "admin:home"}]]},
                        )
                    else:
                        why = (rec or {}).get("reason", "бот не добавлен или нет права публиковать")
                        self.tg.send_html(
                            cid,
                            f"<b>⚠️ Не удалось подключить {ftitle} (<code>{fcid}</code>)</b>\n"
                            f"Причина: <code>{html.escape(str(why))}</code>\n"
                            f"Убедитесь, что бот добавлен <b>администратором</b> с правом публикации сообщений.",
                            reply_markup={"inline_keyboard": [[{"text": "👑 Админ-панель", "callback_data": "admin:home"}]]},
                        )
                    return

            raw_dm_text = (msg.get("text") or "").strip()

            # Creator interactive input states (photo upload / update timer setup)
            if self.is_admin_user(uid) and uid is not None:
                pending = self._admin_pending_action.get(uid)
                if pending:
                    if raw_dm_text.lower() in ("/cancel", "отмена", "cancel"):
                        self._admin_pending_action.pop(uid, None)
                        self._send_admin_panel(cid)
                        return

                    if pending == "await_photo":
                        photos = msg.get("photo")
                        if isinstance(photos, list) and photos:
                            best_file_id = str(photos[-1]["file_id"])
                            self.settings.set_event_photo(best_file_id)
                            self._admin_pending_action.pop(uid, None)
                            self.tg.send_photo(
                                cid,
                                best_file_id,
                                caption="<b>✅ Новое фото уведомления сохранено!</b>\n<i>Оно будет прикрепляться к постам об эвентах и карточке игрока в личке.</i>",
                                reply_markup={"inline_keyboard": [[{"text": "👑 Открыть админ-панель", "callback_data": "admin:home"}]]},
                            )
                            return
                        if isinstance(msg.get("document"), dict) and str(msg["document"].get("mime_type") or "").startswith("image/"):
                            self.tg.send_html(
                                cid,
                                "<b>⚠️ Отправьте картинку именно как фото (сжатое изображение), а не как файл.</b>",
                                reply_markup={"inline_keyboard": [[{"text": "❌ Отмена", "callback_data": "admin:cancel"}]]},
                            )
                            return
                        self.tg.send_html(
                            cid,
                            "<b>🖼 Пришлите фото для уведомлений об эвентах</b> (или нажмите «Отмена»).",
                            reply_markup={"inline_keyboard": [[{"text": "❌ Отмена", "callback_data": "admin:cancel"}]]},
                        )
                        return

                    if pending == "await_update_timer":
                        if not raw_dm_text:
                            self.tg.send_html(
                                cid,
                                "<b>⏰ Пришлите текстом дату/время до обновы</b> (например: <code>31.12 18:00 - Новогодний Рейд</code> или <code>2д 5ч</code>).",
                                reply_markup={"inline_keyboard": [[{"text": "❌ Отмена", "callback_data": "admin:cancel"}]]},
                            )
                            return
                        now_ts = int(time.time())
                        target_ts, upd_title, err = parse_update_timer_input(
                            raw_dm_text, now_ts, default_tz_offset_hours=self.tz_offset_hours
                        )
                        if err is not None or target_ts is None:
                            self.tg.send_html(
                                cid,
                                f"<b>⚠️ {err}</b>",
                                reply_markup={"inline_keyboard": [[{"text": "❌ Отмена", "callback_data": "admin:cancel"}]]},
                            )
                            return
                        self._admin_pending_action.pop(uid, None)
                        if target_ts == 0:
                            self.settings.clear_update_timer()
                            self.tg.send_html(
                                cid,
                                "<b>✅ Таймер до обновы сброшен.</b>",
                                reply_markup={"inline_keyboard": [[{"text": "👑 Админ-панель", "callback_data": "admin:home"}]]},
                            )
                        else:
                            self.settings.set_update_timer(target_ts, upd_title)
                            title_note = f" ({html.escape(upd_title)})" if upd_title else ""
                            rem_str = fmt_countdown_ru(target_ts - now_ts)
                            self.tg.send_html(
                                cid,
                                f"<b>✅ Таймер до обновы{title_note} установлен!</b>\n"
                                f"<b>⏳ Осталось: {rem_str}</b>",
                                reply_markup={"inline_keyboard": [[{"text": "👑 Админ-панель", "callback_data": "admin:home"}]]},
                            )
                        return

            # Regular player in DM: ANY message -> live online + active events + update timer + photo + play link!
            if not self.is_admin_user(uid):
                low_cmd = raw_dm_text.split()[0].split("@")[0].lower() if raw_dm_text.startswith("/") else ""
                if low_cmd in ("/myid", "/id"):
                    self.tg.send_html(cid, f"<b>Ваш Telegram ID:</b> <code>{uid}</code>")
                    return
                self._send_player_dashboard(cid)
                return

            # Creator in DM: any non-command message opens the Admin Panel right away
            if not raw_dm_text.startswith("/"):
                self._send_admin_panel(cid)
                return

        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return

        parts = text.split()
        raw_cmd = parts[0].split("@")[0].lower()
        if "@" in parts[0] and self.tg.bot_username:
            target_bot = parts[0].split("@", 1)[1].lower()
            if target_bot != self.tg.bot_username.lower():
                return
        args = parts[1:]

        if raw_cmd in ("/myid", "/id") and ctype == "private":
            self.tg.send_html(cid, f"<b>Ваш Telegram ID:</b> <code>{uid}</code>")
            return

        if raw_cmd in ("/start", "/help", "/admin", "/panel"):
            if ctype == "private":
                if self.is_admin_user(uid):
                    self._send_admin_panel(cid)
                else:
                    self._send_player_dashboard(cid)
                return
            reply = "<b>⚔️ Бот глобальных эвентов активен! /game — карточка игры, /status — текущие эвенты, /all [текст] — тихий пинг всех (админ), /mute — пауза.</b>"
            self.tg.send_html(
                cid,
                reply,
                reply_markup=build_play_keyboard(self.game_url, self.tg.custom_emoji_btn_ok),
                fallback_markup=build_play_keyboard(self.game_url, False),
            )
            return

        thread_id = int(msg["message_thread_id"]) if msg.get("is_topic_message") and msg.get("message_thread_id") else None

        if raw_cmd == "/game":
            self._send_player_dashboard(cid, message_thread_id=thread_id)
            return

        if raw_cmd in ("/status", "/events"):
            now_ts = int(time.time())
            eff = self.tracker.get_effective_map(now_ts)
            self.tg.send_html(
                cid,
                format_status_message(eff, now_ts, self.tracker.enable_weekend_schedule, self.tg.custom_emoji_text_ok),
                reply_markup=build_play_keyboard(self.game_url, self.tg.custom_emoji_btn_ok, play_label="Играть"),
                fallback_text=format_status_message(eff, now_ts, self.tracker.enable_weekend_schedule, False),
                fallback_markup=build_play_keyboard(self.game_url, False, play_label="Играть"),
                message_thread_id=thread_id,
            )
            return

        if raw_cmd == "/all" and ctype in ("group", "supergroup"):
            self.handle_all_ping(cid, uid, msg, text)
            return

        if raw_cmd in ("/mute", "/unmute") and ctype in ("group", "supergroup"):
            if not self.is_chat_admin(cid, uid, msg=msg):
                self.tg.send_html(
                    cid,
                    "<b>⛔ Только администраторы группы могут менять настройки.</b>",
                    message_thread_id=thread_id,
                )
                return
            mute = raw_cmd == "/mute"
            if self.targets.get(cid) is None:
                self.verify_and_register_chat(cid)
            self.targets.set_muted(cid, mute)
            msg_txt = (
                "<b>🔕 Уведомления отключены. Вернуть: /unmute</b>"
                if mute
                else "<b>🔔 Уведомления снова включены!</b>"
            )
            self.tg.send_html(cid, msg_txt)
            return

        if raw_cmd == "/chats":
            if not self.is_admin_user(uid):
                if ctype == "private":
                    self.tg.send_html(
                        cid,
                        f"<b>⛔ Только для админов.</b>\nВаш Telegram ID: <code>{uid}</code>\n"
                        f"Укажите его в <code>ADMIN_USER_IDS</code>.",
                    )
                return
            self.tg.send_html(cid, self._format_chats_list_html())
            return

        if raw_cmd == "/addchat":
            if not self.is_admin_user(uid):
                if ctype == "private":
                    self.tg.send_html(cid, f"<b>⛔ Только для админов.</b> Ваш ID: <code>{uid}</code>")
                return
            if not args:
                self.tg.send_html(
                    cid,
                    "<b>Использование:</b> <code>/addchat @username_канала</code> или <code>/addchat -1001234567890</code>\n"
                    "Или просто <b>перешли мне любой пост из ТГК</b> — я сам найду и канал, и привязанную группу!",
                )
                return
            ref: Any = args[0].strip()
            try:
                ref = int(ref)
            except ValueError:
                pass
            rec = self.verify_and_register_chat(ref, follow_linked=True)
            if rec and rec.get("can_write"):
                self.tg.send_html(
                    cid,
                    f"<b>✅ Подключено: {html.escape(str(rec.get('title')))} (<code>{rec['chat_id']}</code>)</b>\n"
                    f"Привязанная группа/ТГК тоже проверена! Список: /chats",
                )
            else:
                why = (rec or {}).get("reason", "чат не найден или бот не админ")
                self.tg.send_html(
                    cid,
                    f"<b>⚠️ Не удалось подключить <code>{html.escape(str(ref))}</code></b>\n"
                    f"Причина: <code>{html.escape(str(why))}</code>",
                )
            return

        if raw_cmd == "/check":
            if not self.is_admin_user(uid):
                return
            self.sync_all_known_chats()
            self.process_poll_cycle()
            active = len(self.targets.get_broadcast_targets())
            ds_mode = "Roblox Open Cloud API + Weekend Auto" if self.ds_client.configured else "Только Weekend Auto (ROBLOX_API_KEY не задан)"
            ds_stat = html.escape(str(getattr(self.ds_client, "last_status", "unknown")))
            eff = self.tracker.get_effective_map(int(time.time()))
            ev_lines = []
            for k in ("coins", "luck", "xp"):
                e_info = eff.get(k) or {}
                if e_info.get("active"):
                    rem = max(0, int(e_info.get("end_time", 0)) - int(time.time()))
                    ev_lines.append(f"  • {k}: x{e_info.get('mult'):g} ({e_info.get('source')}, {rem // 60}м)")
            ev_txt = "\n".join(ev_lines) if ev_lines else "  • нет активных"
            self.tg.send_html(
                cid,
                f"<b>✅ Проверка завершена!</b>\n"
                f"• Активных групп/ТГК: <b>{active}</b>\n"
                f"• Источник: <b>{ds_mode}</b>\n"
                f"• Статус API: <code>{ds_stat}</code>\n"
                f"• Ивенты сейчас:\n{ev_txt}",
            )
            return

        if raw_cmd in ("/test_event", "/broadcast_test"):
            if not self.is_admin_user(uid):
                return
            kind_arg = (args[0].lower() if args else "luck")
            if kind_arg not in EVENT_META:
                self.tg.send_html(cid, "<b>Использование:</b> <code>/test_event luck|coins|xp [секунд]</code>")
                return
            dur_sec = 7830  # default 2:10:30 like user's reference!
            if len(args) >= 2:
                try:
                    dur_sec = max(15, min(86400, int(args[1])))
                except ValueError:
                    pass
            now_ts = int(time.time())
            end_ts = now_ts + dur_sec
            if raw_cmd == "/test_event":
                self._send_event_to_chat(cid, kind_arg, 2.0, end_ts, now_ts, is_test=True)
            else:
                ok_c, fail_c = self.broadcast_event(kind_arg, 2.0, end_ts, now_ts, is_test=True)
                self.tg.send_html(cid, f"<b>📣 Тест отправлен: доставлено {ok_c}, ошибок {fail_c}.</b>")

    def _edit_or_send_panel(
        self,
        chat_id: int,
        message_id: Optional[int],
        text: str,
        reply_markup: Dict[str, Any],
        is_photo_msg: bool = False,
    ) -> None:
        if message_id and not is_photo_msg:
            res = self.tg.edit_html(chat_id, message_id, text, reply_markup=reply_markup)
            if res.get("ok") or "message is not modified" in str(res.get("description") or "").lower():
                return
        self.tg.send_html(chat_id, text, reply_markup=reply_markup)

    def handle_callback_query(self, cb: Dict[str, Any]) -> None:
        cb_id = str(cb.get("id") or "")
        data = str(cb.get("data") or "")
        user = cb.get("from") or {}
        uid = int(user["id"]) if "id" in user else None
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        cid = int(chat.get("id", 0))
        mid = int(msg["message_id"]) if "message_id" in msg else None
        is_photo_msg = bool(msg.get("photo"))

        if not cid:
            if cb_id:
                self.tg.answer_callback_query(cb_id)
            return

        if data == "player:refresh":
            now_ts = int(time.time())
            stats = self.game_stats.get_online_stats(force=True)
            online = stats.get("playing") if stats.get("ok") else None
            eff = self.tracker.get_effective_map(now_ts)
            upd_events = self._get_effective_update_events(force_roblox=True)
            text = format_player_dashboard(online, eff, now_ts, upd_events, use_custom_emoji=self.tg.custom_emoji_text_ok)
            kb = build_play_keyboard(
                self.game_url,
                use_custom_emoji=self.tg.custom_emoji_btn_ok,
                include_refresh=True,
                play_label="Играть",
            )
            if mid:
                if is_photo_msg:
                    res = self.tg.edit_caption(cid, mid, text, reply_markup=kb)
                else:
                    res = self.tg.edit_html(cid, mid, text, reply_markup=kb)
                if not res.get("ok") and "message is not modified" not in str(res.get("description") or "").lower():
                    self._send_player_dashboard(cid)
            else:
                self._send_player_dashboard(cid)
            if cb_id:
                self.tg.answer_callback_query(cb_id, "🔄 Статус обновлён!")
            return

        if data.startswith("admin:"):
            if not self.is_admin_user(uid) or uid is None:
                if cb_id:
                    self.tg.answer_callback_query(cb_id, "⛔ Доступ только для создателя.", show_alert=True)
                return

            if data in ("admin:home", "admin:cancel"):
                self._admin_pending_action.pop(uid, None)
                txt, kb = self._build_admin_panel(force_stats=(data == "admin:home"))
                self._edit_or_send_panel(cid, mid, txt, kb, is_photo_msg=is_photo_msg)
                if cb_id:
                    self.tg.answer_callback_query(cb_id, "Отменено" if data == "admin:cancel" else "Обновлено")
                return

            if data == "admin:set_photo":
                self._admin_pending_action[uid] = "await_photo"
                prompt = (
                    "<b>🖼 Загрузка фото для уведомлений</b>\n\n"
                    "Просто <b>отправь сюда картинку</b> (как обычное фото в Telegram).\n"
                    "Оно сразу станет фото для всех постов об эвентах и для карточки игрока в личке!"
                )
                kb = {"inline_keyboard": [[{"text": "❌ Отмена", "callback_data": "admin:cancel"}]]}
                self._edit_or_send_panel(cid, mid, prompt, kb, is_photo_msg=is_photo_msg)
                if cb_id:
                    self.tg.answer_callback_query(cb_id)
                return

            if data == "admin:clear_photo":
                self._admin_pending_action.pop(uid, None)
                self.settings.set_event_photo(None)
                txt, kb = self._build_admin_panel()
                self._edit_or_send_panel(cid, mid, txt, kb, is_photo_msg=is_photo_msg)
                if cb_id:
                    self.tg.answer_callback_query(cb_id, "🗑 Фото удалено")
                return

            if data == "admin:set_timer":
                self._admin_pending_action[uid] = "await_update_timer"
                tz_sign = f"+{self.tz_offset_hours}" if self.tz_offset_hours >= 0 else str(self.tz_offset_hours)
                prompt = (
                    "<b>⏰ Установка таймера до обновы</b>\n\n"
                    "Отправь дату и время (по умолчанию <b>UTC" + tz_sign + "</b>) или длительность:\n"
                    "• <code>31.12.2026 18:00</code>\n"
                    "• <code>31.12 18:00 - Новогодний Рейд</code>\n"
                    "• <code>31.12 20:00 UTC+5 - Обнова</code>\n"
                    "• <code>2д 5ч - Новогодний Рейд</code>\n"
                    "• <code>сброс</code> — убрать таймер"
                )
                kb = {"inline_keyboard": [[{"text": "❌ Отмена", "callback_data": "admin:cancel"}]]}
                self._edit_or_send_panel(cid, mid, prompt, kb, is_photo_msg=is_photo_msg)
                if cb_id:
                    self.tg.answer_callback_query(cb_id)
                return

            if data == "admin:clear_timer":
                self._admin_pending_action.pop(uid, None)
                self.settings.clear_update_timer()
                txt, kb = self._build_admin_panel()
                self._edit_or_send_panel(cid, mid, txt, kb, is_photo_msg=is_photo_msg)
                if cb_id:
                    self.tg.answer_callback_query(cb_id, "✅ Таймер сброшен")
                return

            if data == "admin:chats":
                kb = {
                    "inline_keyboard": [
                        [{"text": "🔄 Перепроверить права", "callback_data": "admin:check"}],
                        [{"text": "⬅️ Назад в панель", "callback_data": "admin:home"}],
                    ]
                }
                self._edit_or_send_panel(cid, mid, self._format_chats_list_html(), kb, is_photo_msg=is_photo_msg)
                if cb_id:
                    self.tg.answer_callback_query(cb_id)
                return

            if data == "admin:check":
                if cb_id:
                    self.tg.answer_callback_query(cb_id, "🔄 Проверяю Roblox и чаты...")
                self.sync_all_known_chats()
                self.process_poll_cycle()
                txt, kb = self._build_admin_panel(force_stats=True)
                self._edit_or_send_panel(cid, mid, txt, kb, is_photo_msg=is_photo_msg)
                return

            if data == "admin:test_menu":
                kb = {
                    "inline_keyboard": [
                        [
                            {"text": "🍀 Удача х2", "callback_data": "admin:test_one:luck"},
                            {"text": "🪙 Монеты х2", "callback_data": "admin:test_one:coins"},
                            {"text": "⚡ Опыт х2", "callback_data": "admin:test_one:xp"},
                        ],
                        [{"text": "⬅️ Назад", "callback_data": "admin:home"}],
                    ]
                }
                self._edit_or_send_panel(
                    cid,
                    mid,
                    "<b>🧪 Тест уведомления (только в этот чат)</b>\nВыберите эвент для отправки тестового поста с живым таймером:",
                    kb,
                    is_photo_msg=is_photo_msg,
                )
                if cb_id:
                    self.tg.answer_callback_query(cb_id)
                return

            if data.startswith("admin:test_one:"):
                kind = data.split(":", 2)[2]
                if kind in EVENT_META:
                    now_ts = int(time.time())
                    self._send_event_to_chat(cid, kind, 2.0, now_ts + 7830, now_ts, is_test=True)
                    if cb_id:
                        self.tg.answer_callback_query(cb_id, f"🧪 Тест {EVENT_META[kind]['short_ru']} отправлен!")
                return

            if data == "admin:broadcast_menu":
                active_cnt = len(self.targets.get_broadcast_targets())
                kb = {
                    "inline_keyboard": [
                        [
                            {"text": "🍀 Удача х2", "callback_data": "admin:broadcast_one:luck"},
                            {"text": "🪙 Монеты х2", "callback_data": "admin:broadcast_one:coins"},
                            {"text": "⚡ Опыт х2", "callback_data": "admin:broadcast_one:xp"},
                        ],
                        [{"text": "⬅️ Назад", "callback_data": "admin:home"}],
                    ]
                }
                self._edit_or_send_panel(
                    cid,
                    mid,
                    f"<b>📣 Тестовая рассылка во все чаты ({active_cnt} актив.)</b>\n"
                    f"Выберите эвент — пост уйдёт во все подключённые группы и ТГК:",
                    kb,
                    is_photo_msg=is_photo_msg,
                )
                if cb_id:
                    self.tg.answer_callback_query(cb_id)
                return

            if data.startswith("admin:broadcast_one:"):
                kind = data.split(":", 2)[2]
                if kind in EVENT_META:
                    now_ts = int(time.time())
                    ok_c, fail_c = self.broadcast_event(kind, 2.0, now_ts + 7830, now_ts, is_test=True)
                    if cb_id:
                        self.tg.answer_callback_query(cb_id, f"📣 Отправлено: {ok_c}, ошибок: {fail_c}", show_alert=True)
                    txt, kb = self._build_admin_panel()
                    self._edit_or_send_panel(cid, mid, txt, kb, is_photo_msg=is_photo_msg)
                return

            if data == "admin:preview_player":
                self._send_player_dashboard(cid, force_stats=True)
                if cb_id:
                    self.tg.answer_callback_query(cb_id, "👁 Отправлено превью карточки игрока!")
                return

        if cb_id:
            self.tg.answer_callback_query(cb_id)

    def process_poll_cycle(self) -> None:
        self.tracker.poll_datastore()
        now_ts = int(time.time())
        started, ended, _ = self.tracker.evaluate_transitions(now_ts)

        for ev in started:
            kind = ev["kind"]
            mult = float(ev["mult"])
            end_time = int(ev["end_time"])
            change = ev.get("change", "started")
            # If upgraded or extended AND live posts already exist -> update them in-place instead of spamming!
            if change in ("extended", "upgraded") and self.active_msgs.count_live_for_kind(kind) > 0:
                cnt = self.active_msgs.update_event_params(kind, mult, end_time)
                log.info("Updated %d live %s post(s) in-place (%s -> x%g, end=%s)", cnt, kind, change, mult, end_time)
            else:
                self.broadcast_event(kind, mult, end_time, now_ts, is_test=False)

        for kind in ended:
            # Force immediate final edit ("ЗАВЕРШЁН") on all live posts of this kind
            self.active_msgs.update_event_params(kind, 1.0, 0)

    def _timer_tick_once(self) -> None:
        """Edits due live countdown messages using adaptive throttling to prevent Telegram 429 errors."""
        now_f = time.time()
        now_ts = int(now_f)
        msgs = self.active_msgs.list_all()
        if not msgs:
            return
        total_active = len(msgs)
        markup = build_play_keyboard(self.game_url, use_custom_emoji=self.tg.custom_emoji_btn_ok)

        for rec in msgs:
            if self._stop.is_set():
                return
            next_at = float(rec.get("next_edit_at", 0.0))
            if now_f < next_at:
                continue

            cid = int(rec["chat_id"])
            mid = int(rec["message_id"])
            kind = str(rec["kind"])
            mult = float(rec.get("mult", 2.0))
            end_time = int(rec.get("end_time", 0))
            rem = max(0, end_time - now_ts)

            # Use original mult on final "ЗАВЕРШЁН" banner (if end_time was zeroed by stop, keep >= 2 for display)
            disp_mult = mult if mult > 1.0 else 2.0
            new_text = format_event_post(kind, disp_mult, end_time, now_ts, use_custom_emoji=self.tg.custom_emoji_text_ok)

            if new_text == rec.get("last_text"):
                if rem <= 0:
                    self.active_msgs.remove(cid, mid)
                else:
                    interval = compute_adaptive_edit_interval(total_active, rem, self.timer_min_interval)
                    self.active_msgs.defer_edit(cid, mid, now_f + interval)
                continue

            if rec.get("has_photo"):
                res = self.tg.edit_caption(cid, mid, new_text, reply_markup=markup)
            else:
                res = self.tg.edit_html(cid, mid, new_text, reply_markup=markup)
            if res.get("ok"):
                if rem <= 0:
                    self.active_msgs.remove(cid, mid)
                else:
                    interval = compute_adaptive_edit_interval(total_active, rem, self.timer_min_interval)
                    self.active_msgs.mark_edited(cid, mid, new_text, time.time() + interval)
            else:
                code = int(res.get("error_code") or 0)
                desc = str(res.get("description") or "")
                low = desc.lower()
                if "message is not modified" in low:
                    if rem <= 0:
                        self.active_msgs.remove(cid, mid)
                    else:
                        interval = compute_adaptive_edit_interval(total_active, rem, self.timer_min_interval)
                        self.active_msgs.mark_edited(cid, mid, new_text, time.time() + interval)
                elif code == 429:
                    retry_after = int(((res.get("parameters") or {}).get("retry_after")) or 10)
                    log.warning("Timer edit 429 on %s:%s -> backing off %ss", cid, mid, retry_after + 2)
                    self.active_msgs.defer_edit(cid, mid, time.time() + retry_after + 2.0)
                elif code in (400, 403) and any(
                    tok in low
                    for tok in (
                        "message to edit not found",
                        "message can't be edited",
                        "chat not found",
                        "forbidden",
                        "not enough rights",
                        "kicked",
                    )
                ):
                    log.info("Stopping live timer for %s:%s (%s)", cid, mid, desc)
                    self.active_msgs.remove(cid, mid)
                else:
                    # Transient network/server glitch -> retry in 15s
                    self.active_msgs.defer_edit(cid, mid, time.time() + 15.0)

            # Small pacing gap (~10 edits/sec ceiling across all chats)
            time.sleep(0.10)

    def _timer_update_loop(self) -> None:
        log.info("Live countdown timer loop started (min_interval=%ss)", self.timer_min_interval)
        while not self._stop.is_set():
            try:
                self._timer_tick_once()
            except Exception as e:
                log.exception("Unhandled error in timer loop: %s", e)
            self._stop.wait(1.0)

    def _poll_roblox_loop(self) -> None:
        interval = max(10, int(self.cfg.get("poll_interval_sec") or 15))
        log.info(
            "Roblox monitor started (interval=%ss, universe=%s, datastore=%s, api_key=%s, weekend=%s)",
            interval,
            self.cfg["roblox_universe_id"],
            self.cfg["roblox_datastore_name"],
            "SET" if self.ds_client.configured else "NOT_SET",
            self.tracker.enable_weekend_schedule,
        )
        while not self._stop.is_set():
            try:
                self.process_poll_cycle()
            except Exception as e:
                log.exception("Unhandled error in Roblox poll cycle: %s", e)
            self._stop.wait(interval)

    def _telegram_loop(self) -> None:
        offset = 0
        log.info("Telegram long-polling started as @%s (id=%s)", self.tg.bot_username, self.tg.bot_id)
        while not self._stop.is_set():
            updates = self.tg.get_updates(offset=offset, timeout=25)
            for upd in updates:
                offset = max(offset, int(upd.get("update_id", 0)) + 1)
                log.info("Update #%s keys=%s", upd.get("update_id"), [k for k in upd.keys() if k != "update_id"])
                try:
                    if "my_chat_member" in upd:
                        self.handle_my_chat_member(upd["my_chat_member"])
                    elif "chat_member" in upd:
                        self.handle_chat_member(upd["chat_member"])
                    elif "channel_post" in upd:
                        post = upd["channel_post"]
                        if isinstance(post, dict) and isinstance(post.get("chat"), dict):
                            self.handle_passive_discovery(post["chat"])
                    elif "callback_query" in upd:
                        self.handle_callback_query(upd["callback_query"])
                    elif "message" in upd:
                        self.handle_message(upd["message"])
                except Exception as e:
                    log.exception("Failed handling Telegram update: %s", e)

    def _start_http_server_if_enabled(self) -> Optional[ThreadingHTTPServer]:
        port = int(self.cfg.get("port") or 0)
        if port <= 0:
            return None
        bot_ref = self
        push_token = str(self.cfg.get("push_token") or "")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                log.info("HTTP %s", fmt % args)

            def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path.split("?")[0] in ("/", "/health"):
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "bot": bot_ref.tg.bot_username,
                            "active_targets": len(bot_ref.targets.get_broadcast_targets()),
                            "live_timers": len(bot_ref.active_msgs.list_all()),
                            "events": bot_ref.tracker.get_effective_map(),
                        },
                    )
                    return
                self._send_json(404, {"ok": False, "error": "Not found"})

            def do_POST(self) -> None:
                if self.path.split("?")[0] != "/api/event":
                    self._send_json(404, {"ok": False, "error": "Not found"})
                    return
                if not push_token:
                    self._send_json(403, {"ok": False, "error": "Webhook disabled (PUSH_TOKEN not set)"})
                    return
                auth = self.headers.get("Authorization", "")
                hdr_tok = self.headers.get("X-Push-Token", "")
                provided = auth[7:].strip() if auth.startswith("Bearer ") else hdr_tok.strip()
                if provided != push_token:
                    self._send_json(401, {"ok": False, "error": "Unauthorized"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON"})
                    return

                now_ts = int(time.time())
                items = body.get("events") if isinstance(body.get("events"), list) else [body]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    kind = str(item.get("event") or item.get("kind") or "").lower().strip()
                    if kind not in EVENT_META:
                        continue
                    mult = float(item.get("mult", 1) or 1)
                    end_time = int(item.get("endTime") or item.get("end_time") or 0)
                    dur = int(item.get("durationSec") or item.get("duration_sec") or 0)
                    if end_time <= 0 and dur > 0:
                        end_time = now_ts + dur
                    bot_ref.tracker.ingest_manual_push(kind, mult, end_time)

                started, ended, cur = bot_ref.tracker.evaluate_transitions(now_ts)
                sent_total = 0
                for ev in started:
                    ok_c, _ = bot_ref.broadcast_event(ev["kind"], float(ev["mult"]), int(ev["end_time"]), now_ts)
                    sent_total += ok_c
                for k in ended:
                    bot_ref.active_msgs.update_event_params(k, 1.0, 0)
                self._send_json(200, {"ok": True, "announced": len(started), "sent_chats": sent_total, "events": cur})

        host = str(self.cfg.get("listen_host") or "0.0.0.0")
        srv = ThreadingHTTPServer((host, port), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True, name="http-webhook")
        t.start()
        log.info("HTTP webhook/health server listening on %s:%s", host, port)
        return srv

    def run(self) -> None:
        me = self.tg.get_me()
        if not me.get("ok"):
            log.error("Invalid BOT_TOKEN or Telegram unreachable: %s", me)
            sys.exit(1)

        log.info("Logged in as @%s (id=%s)", self.tg.bot_username, self.tg.bot_id)
        self.setup_bot_commands()
        self.sync_all_known_chats()
        http_srv = self._start_http_server_if_enabled()

        monitor_thread = threading.Thread(target=self._poll_roblox_loop, daemon=True, name="roblox-monitor")
        monitor_thread.start()

        timer_thread = threading.Thread(target=self._timer_update_loop, daemon=True, name="live-timer")
        timer_thread.start()

        daily_game_thread = threading.Thread(target=self._daily_game_broadcast_loop, daemon=True, name="daily-game-9msk")
        daily_game_thread.start()

        try:
            self._telegram_loop()
        except KeyboardInterrupt:
            log.info("Shutting down...")
        finally:
            self._stop.set()
            if http_srv:
                http_srv.shutdown()


def main() -> None:
    cfg = load_config()
    if not cfg.get("bot_token") or str(cfg["bot_token"]).startswith("PUT_YOUR_"):
        log.error("BOT_TOKEN is not configured! Set BOT_TOKEN in .env / Bothost env vars or config.json.")
        sys.exit(1)
    EventBroadcasterBot(cfg).run()


if __name__ == "__main__":
    main()
