"""Issekai Tower Defense — Global Events Telegram Broadcaster Bot.

Automatically posts Global Event notifications (Coins / Luck / XP) to EVERY
Telegram group, supergroup, and channel (ТГК) where the bot has permission to write.

Features:
- Auto-discovers groups & channels via `my_chat_member`, `channel_post`, `message`, and `EXTRA_CHAT_IDS`.
- Polls Roblox Open Cloud DataStore `IssekaiTD_GlobalEvents_v1` (CoinBoostEvent, LuckBoostEvent, XpBoostEvent).
- Built-in 1:1 UTC+0 Weekend Auto-Schedule (Sat = x2 Coins, Sun = x2 Luck) matching InventoryServer.lua.
- Combo-grouping if 2-3 events start together + atomic state persistence (zero duplicate spam on restart).
- Optional HTTP Push Webhook (`POST /api/event`) + `/health` endpoint for Bothost / VPS hosting.
"""
from __future__ import annotations

import html
import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

import requests

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from events_monitor import GlobalEventTracker, RobloxDataStoreClient
from formatter import (
    EVENT_META,
    build_play_keyboard,
    format_event_announcement,
    format_event_ended,
    format_status_message,
)
from storage import EventStateStore, TargetStore

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DATA_DIR = os.path.join(BASE_DIR, "data")
TARGETS_PATH = os.path.join(DATA_DIR, "targets.json")
STATE_PATH = os.path.join(DATA_DIR, "event_state.json")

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
        "admin_user_ids": [],
        "extra_chat_ids": [],
        "notify_event_end": False,
        "announce_on_startup": True,
        "enable_weekend_schedule": True,
        "push_token": "",
        "listen_host": "0.0.0.0",
        "port": 0,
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
    if os.environ.get("PORT"):
        try:
            cfg["port"] = int(os.environ["PORT"])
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

    if "NOTIFY_EVENT_END" in os.environ:
        cfg["notify_event_end"] = _parse_bool(os.environ["NOTIFY_EVENT_END"], False)
    else:
        cfg["notify_event_end"] = _parse_bool(cfg.get("notify_event_end"), False)

    if "ANNOUNCE_ON_STARTUP" in os.environ:
        cfg["announce_on_startup"] = _parse_bool(os.environ["ANNOUNCE_ON_STARTUP"], True)
    else:
        cfg["announce_on_startup"] = _parse_bool(cfg.get("announce_on_startup"), True)

    if "ENABLE_WEEKEND_SCHEDULE" in os.environ:
        cfg["enable_weekend_schedule"] = _parse_bool(os.environ["ENABLE_WEEKEND_SCHEDULE"], True)
    else:
        cfg["enable_weekend_schedule"] = _parse_bool(cfg.get("enable_weekend_schedule"), True)

    return cfg


def member_can_write(chat_type: str, member: Dict[str, Any]) -> Tuple[bool, str]:
    """Determines whether the bot is allowed to send messages/posts in a given chat."""
    status = str(member.get("status", ""))
    if chat_type == "channel":
        if status == "administrator":
            # In channels, admins can post unless can_post_messages is explicitly False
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


class TelegramClient:
    """Lightweight resilient Telegram Bot API wrapper using requests."""

    def __init__(self, token: str) -> None:
        self.token = token.strip()
        self.base_url = f"https://api.telegram.org/bot{self.token}"
        self._session = requests.Session()
        self.bot_id: Optional[int] = None
        self.bot_username: str = ""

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
                "allowed_updates": ["message", "channel_post", "my_chat_member", "callback_query"],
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
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": disable_preview,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup

        for attempt in range(3):
            res = self.call("sendMessage", payload, timeout=20)
            if res.get("ok"):
                return res
            code = int(res.get("error_code") or 0)
            if code == 429:
                retry_after = int(((res.get("parameters") or {}).get("retry_after")) or 2)
                log.warning("Telegram 429 on chat %s, sleeping %ss (attempt %s)", chat_id, retry_after, attempt + 1)
                time.sleep(min(retry_after + 0.5, 30.0))
                continue
            return res
        return {"ok": False, "error_code": 429, "description": "Rate limit exceeded"}


class EventBroadcasterBot:
    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg
        self.tg = TelegramClient(cfg["bot_token"])
        self.targets = TargetStore(TARGETS_PATH)
        self.state_store = EventStateStore(STATE_PATH)
        self.ds_client = RobloxDataStoreClient(
            api_key=cfg["roblox_api_key"],
            universe_id=cfg["roblox_universe_id"],
            datastore_name=cfg["roblox_datastore_name"],
        )
        self.tracker = GlobalEventTracker(
            state_store=self.state_store,
            ds_client=self.ds_client,
            enable_weekend_schedule=bool(cfg["enable_weekend_schedule"]),
            announce_on_startup=bool(cfg["announce_on_startup"]),
        )
        self.admin_ids = set(cfg.get("admin_user_ids") or [])
        self.game_url = str(cfg.get("game_url") or "")
        self.notify_event_end = bool(cfg.get("notify_event_end", False))
        self._stop = threading.Event()
        self._broadcast_lock = threading.Lock()

    def is_admin_user(self, user_id: Optional[int]) -> bool:
        if user_id is None:
            return False
        if not self.admin_ids:
            return False
        return int(user_id) in self.admin_ids

    def is_chat_admin(self, chat_id: int, user_id: Optional[int]) -> bool:
        if user_id is None:
            return False
        if self.is_admin_user(user_id):
            return True
        res = self.tg.call("getChatMember", {"chat_id": chat_id, "user_id": user_id}, timeout=10)
        if res.get("ok") and isinstance(res.get("result"), dict):
            return res["result"].get("status") in ("administrator", "creator")
        return False

    def verify_and_register_chat(self, chat_ref: Any) -> Optional[Dict[str, Any]]:
        """Resolves a chat ID or @username, checks bot permissions via getChatMember, and updates TargetStore."""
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
        return rec

    def sync_all_known_chats(self) -> None:
        # 1. Extra chat IDs / @usernames from env/config
        for ref in self.cfg.get("extra_chat_ids") or []:
            parsed_ref: Any = ref
            try:
                parsed_ref = int(ref)
            except ValueError:
                pass
            self.verify_and_register_chat(parsed_ref)
            time.sleep(0.05)

        # 2. Re-verify already saved chats so permissions stay 100% accurate
        for rec in self.targets.list_all():
            self.verify_and_register_chat(int(rec["chat_id"]))
            time.sleep(0.05)

    def broadcast_html(self, text: str, include_play_btn: bool = True) -> Tuple[int, int]:
        """Broadcasts an HTML message to EVERY enabled group, supergroup, and channel (ТГК)."""
        markup = build_play_keyboard(self.game_url) if include_play_btn else None
        sent_ok = 0
        failed = 0
        with self._broadcast_lock:
            targets = self.targets.get_broadcast_targets()
            if not targets:
                log.info("Broadcast skipped: no connected groups/channels yet.")
                return 0, 0
            log.info("Broadcasting to %d target(s)...", len(targets))
            for t in targets:
                cid = int(t["chat_id"])
                res = self.tg.send_html(cid, text, reply_markup=markup)
                if res.get("ok"):
                    sent_ok += 1
                else:
                    params = res.get("parameters") or {}
                    migrated_to = params.get("migrate_to_chat_id")
                    if migrated_to:
                        new_cid = int(migrated_to)
                        log.info("Chat %s migrated to supergroup %s; retrying send", cid, new_cid)
                        self.targets.migrate_chat_id(cid, new_cid)
                        retry = self.tg.send_html(new_cid, text, reply_markup=markup)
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
        log.info("Broadcast finished: ok=%d, failed=%d", sent_ok, failed)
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
        # In groups/supergroups, send a short friendly greeting when freshly added with write permission
        old_status = str((upd.get("old_chat_member") or {}).get("status", ""))
        if ctype in ("group", "supergroup") and can_write and old_status in ("left", "kicked", ""):
            self.tg.send_html(
                cid,
                "✅ <b>Бот глобальных ивентов Issekai Tower Defense подключён!</b>\n\n"
                "Я буду автоматически сообщать в этот чат о старте глобальных бустов:\n"
                "🪙 <b>Монеты</b>  •  🍀 <b>Удача</b>  •  ⚡ <b>Опыт</b>\n\n"
                "Команды: /status — текущие ивенты, /mute — отключить уведомления.",
                reply_markup=build_play_keyboard(self.game_url),
            )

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

        # Auto-discover any group/supergroup where the bot sees activity
        if ctype in ("group", "supergroup"):
            self.handle_passive_discovery(chat)

        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return

        parts = text.split()
        raw_cmd = parts[0].split("@")[0].lower()
        # Ignore commands explicitly addressed to another bot
        if "@" in parts[0] and self.tg.bot_username:
            target_bot = parts[0].split("@", 1)[1].lower()
            if target_bot != self.tg.bot_username.lower():
                return

        args = parts[1:]

        if raw_cmd in ("/start", "/help"):
            if ctype == "private":
                reply = (
                    "⚔️ <b>Issekai Tower Defense — Бот Глобальных Ивентов</b>\n\n"
                    "Добавь меня в любую <b>группу</b> или администратором в <b>Telegram-канал (ТГК)</b> "
                    "с правом публикации сообщений — я подключусь <b>автоматически</b> и начну сообщать о старте "
                    "всех глобальных ивентов:\n"
                    "• 🪙 <b>Монеты</b> (ручные + выходные Сб x2)\n"
                    "• 🍀 <b>Удача</b> (ручные + выходные Вс x2)\n"
                    "• ⚡ <b>Опыт (XP)</b>\n\n"
                    "<b>Команды:</b>\n"
                    "/status — какие ивенты активны прямо сейчас\n"
                    "/chats — список подключённых групп и ТГК (админ)\n"
                    "/check — перепроверить права и опросить Roblox (админ)\n"
                    "/test_event [coins|luck|xp|combo] — предпросмотр поста (админ)\n"
                    "/broadcast_test [coins|luck|xp|combo] — тестовая рассылка во все чаты (админ)"
                )
            else:
                reply = (
                    "⚔️ <b>Issekai TD Global Events Bot активен в этом чате!</b>\n"
                    "Используйте /status чтобы посмотреть текущие ивенты, или /mute для паузы уведомлений."
                )
            self.tg.send_html(cid, reply, reply_markup=build_play_keyboard(self.game_url))
            return

        if raw_cmd in ("/status", "/events"):
            now_ts = int(time.time())
            eff = self.tracker.get_effective_map(now_ts)
            self.tg.send_html(
                cid,
                format_status_message(eff, now_ts, self.tracker.enable_weekend_schedule),
                reply_markup=build_play_keyboard(self.game_url),
            )
            return

        if raw_cmd in ("/mute", "/unmute") and ctype in ("group", "supergroup"):
            if not self.is_chat_admin(cid, uid):
                self.tg.send_html(cid, "⛔ Только администраторы группы могут менять настройки уведомлений.")
                return
            mute = raw_cmd == "/mute"
            if self.targets.get(cid) is None:
                self.verify_and_register_chat(cid)
            self.targets.set_muted(cid, mute)
            msg_txt = (
                "🔕 Уведомления о глобальных ивентах в этом чате приостановлены. Вернуть: /unmute"
                if mute
                else "🔔 Уведомления о глобальных ивентах снова включены!"
            )
            self.tg.send_html(cid, msg_txt)
            return

        if raw_cmd == "/chats":
            if not self.is_admin_user(uid):
                if ctype == "private":
                    self.tg.send_html(
                        cid,
                        f"⛔ Команда только для админов.\nВаш Telegram ID: <code>{uid}</code>\n"
                        f"Добавьте его в <code>ADMIN_USER_IDS</code> в настройках бота.",
                    )
                return
            all_chats = self.targets.list_all()
            if not all_chats:
                self.tg.send_html(
                    cid,
                    "📭 Пока нет подключённых групп и каналов.\n"
                    "Добавьте бота в любую группу или админом в ТГК (с правом публиковать посты) — он появится здесь автоматически!",
                )
                return
            lines = [f"📋 <b>Подключённые чаты и ТГК ({len(all_chats)}):</b>", ""]
            active_cnt = 0
            for rec in all_chats:
                is_on = bool(rec.get("enabled") and rec.get("can_write") and not rec.get("muted"))
                if is_on:
                    active_cnt += 1
                badge = "🟢" if is_on else ("🔕" if rec.get("muted") else "🔴")
                kind_lbl = "ТГК" if rec.get("type") == "channel" else "Группа"
                title = html.escape(str(rec.get("title") or rec.get("chat_id")))
                uname = f" (@{html.escape(str(rec['username']))})" if rec.get("username") else ""
                lines.append(f"{badge} <b>[{kind_lbl}]</b> {title}{uname} — <code>{rec['chat_id']}</code>")
            lines.extend(["", f"Активных для рассылки: <b>{active_cnt}</b>"])
            self.tg.send_html(cid, "\n".join(lines))
            return

        if raw_cmd == "/check":
            if not self.is_admin_user(uid):
                return
            self.sync_all_known_chats()
            self.process_poll_cycle()
            active = len(self.targets.get_broadcast_targets())
            ds_mode = "Roblox Open Cloud API + Weekend Auto" if self.ds_client.configured else "Только Weekend Auto (ROBLOX_API_KEY не задан)"
            self.tg.send_html(
                cid,
                f"✅ Проверка завершена!\n• Активных групп/ТГК: <b>{active}</b>\n• Источник: <b>{ds_mode}</b>",
            )
            return

        if raw_cmd in ("/test_event", "/broadcast_test"):
            if not self.is_admin_user(uid):
                return
            kind_arg = (args[0].lower() if args else "coins")
            now_ts = int(time.time())
            if kind_arg == "combo":
                sample = [
                    {"kind": "coins", "mult": 2.0, "end_time": now_ts + 3600, "source": "manual", "change": "started"},
                    {"kind": "luck", "mult": 2.0, "end_time": now_ts + 3600, "source": "manual", "change": "started"},
                    {"kind": "xp", "mult": 2.0, "end_time": now_ts + 3600, "source": "manual", "change": "started"},
                ]
            elif kind_arg in EVENT_META:
                sample = [
                    {"kind": kind_arg, "mult": 2.0, "end_time": now_ts + 3600, "source": "manual", "change": "started"}
                ]
            else:
                self.tg.send_html(cid, "Использование: <code>/test_event coins|luck|xp|combo</code>")
                return

            msg_html = format_event_announcement(sample, now_ts)
            if raw_cmd == "/test_event":
                self.tg.send_html(cid, msg_html, reply_markup=build_play_keyboard(self.game_url))
            else:
                ok_c, fail_c = self.broadcast_html(msg_html, include_play_btn=True)
                self.tg.send_html(cid, f"📣 Тестовая рассылка завершена: доставлено <b>{ok_c}</b>, ошибок <b>{fail_c}</b>.")

    def process_poll_cycle(self) -> None:
        self.tracker.poll_datastore()
        now_ts = int(time.time())
        started, ended, _ = self.tracker.evaluate_transitions(now_ts)
        if started:
            text = format_event_announcement(started, now_ts)
            self.broadcast_html(text, include_play_btn=True)
        if ended and self.notify_event_end:
            for kind in ended:
                self.broadcast_html(format_event_ended(kind), include_play_btn=False)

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
                try:
                    if "my_chat_member" in upd:
                        self.handle_my_chat_member(upd["my_chat_member"])
                    elif "channel_post" in upd:
                        post = upd["channel_post"]
                        if isinstance(post, dict) and isinstance(post.get("chat"), dict):
                            self.handle_passive_discovery(post["chat"])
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
                sent_ok = 0
                if started:
                    sent_ok, _ = bot_ref.broadcast_html(format_event_announcement(started, now_ts), True)
                if ended and bot_ref.notify_event_end:
                    for k in ended:
                        bot_ref.broadcast_html(format_event_ended(k), False)
                self._send_json(200, {"ok": True, "announced": len(started), "sent_chats": sent_ok, "events": cur})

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
        self.sync_all_known_chats()
        http_srv = self._start_http_server_if_enabled()

        monitor_thread = threading.Thread(target=self._poll_roblox_loop, daemon=True, name="roblox-monitor")
        monitor_thread.start()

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
