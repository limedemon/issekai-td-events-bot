"""Unit tests for Issekai TD Global Events Bot (custom emoji format, live timer, permissions, schedule, dedupe)."""
from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import (
    GROUP_ADMIN_COMMANDS,
    GROUP_MEMBER_COMMANDS,
    INVISIBLE_MENTION_CHAR,
    EventBroadcasterBot,
    build_invisible_ping_chunks,
    compute_adaptive_edit_interval,
    member_can_write,
)
from events_monitor import GlobalEventTracker, get_weekend_event_schedule, merge_event
from formatter import (
    EMOJI_COINS_ID,
    EMOJI_GAME_ID,
    EMOJI_LUCK_ID,
    EMOJI_TIME_ID,
    EMOJI_XP_ID,
    build_play_keyboard,
    fmt_hms,
    format_event_post,
    format_status_message,
)
from storage import ActiveMessagesStore, ChatMembersStore, EventStateStore, TargetStore


class TestIssekaiEventsBot(unittest.TestCase):
    def test_custom_emoji_bold_format_and_button(self) -> None:
        now = 1_800_000_000
        # 2:10:30 = 7830s
        self.assertEqual(fmt_hms(7830), "2:10:30")
        luck_html = format_event_post("luck", 2.0, now + 7830, now, use_custom_emoji=True)
        self.assertEqual(
            luck_html,
            f'<b><tg-emoji emoji-id="{EMOJI_LUCK_ID}">🍀</tg-emoji> ЭВЕНТ Х2 УДАЧИ ЗАПУЩЕН '
            f'<tg-emoji emoji-id="{EMOJI_LUCK_ID}">🍀</tg-emoji>\n'
            f'<tg-emoji emoji-id="{EMOJI_TIME_ID}">⏳</tg-emoji> истекает через: 2:10:30</b>',
        )
        coins_html = format_event_post("coins", 2.0, now + 65, now, use_custom_emoji=True)
        self.assertIn(EMOJI_COINS_ID, coins_html)
        self.assertIn("ЭВЕНТ Х2 МОНЕТ ЗАПУЩЕН", coins_html)
        self.assertIn("0:01:05", coins_html)

        xp_html = format_event_post("xp", 3.0, now + 3600, now, use_custom_emoji=True)
        self.assertIn(EMOJI_XP_ID, xp_html)
        self.assertIn("ЭВЕНТ Х3 ОПЫТА ЗАПУЩЕН", xp_html)

        ended_html = format_event_post("luck", 2.0, now, now, use_custom_emoji=True)
        self.assertIn("ЗАВЕРШЁН", ended_html)

        kb = build_play_keyboard("https://www.roblox.com/games/75491047518678", use_custom_emoji=True)
        assert kb is not None
        btn = kb["inline_keyboard"][0][0]
        self.assertEqual(btn["text"], "Зайти в игру")
        self.assertEqual(btn["icon_custom_emoji_id"], EMOJI_GAME_ID)

    def test_adaptive_timer_interval(self) -> None:
        # 1..5 chats -> 5s when <= 1h, 10s when > 1h
        self.assertEqual(compute_adaptive_edit_interval(3, 600, 5), 5.0)
        self.assertEqual(compute_adaptive_edit_interval(3, 7200, 5), 10.0)
        # 120 active chats -> auto-scales to 12s to stay <= 10 req/s globally!
        self.assertEqual(compute_adaptive_edit_interval(120, 120, 5), 12.0)

    def test_permissions_channel_and_group(self) -> None:
        self.assertTrue(member_can_write("channel", {"status": "administrator", "can_post_messages": True})[0])
        self.assertFalse(member_can_write("channel", {"status": "administrator", "can_post_messages": False})[0])
        self.assertFalse(member_can_write("channel", {"status": "member"})[0])
        self.assertTrue(member_can_write("group", {"status": "member"})[0])
        self.assertTrue(member_can_write("supergroup", {"status": "administrator"})[0])
        self.assertFalse(member_can_write("supergroup", {"status": "restricted", "can_send_messages": False})[0])
        self.assertTrue(member_can_write("supergroup", {"status": "restricted", "can_send_messages": True})[0])
        self.assertFalse(member_can_write("supergroup", {"status": "kicked"})[0])

    def test_weekend_schedule_matches_lua(self) -> None:
        sat = int(dt.datetime(2026, 12, 26, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp())
        wk_sat = get_weekend_event_schedule(sat)
        self.assertEqual(wk_sat["coins"][0], 2.0)
        self.assertEqual(wk_sat["coins"][1] - sat, 12 * 3600)
        self.assertEqual(wk_sat["luck"][0], 1.0)

        sun = int(dt.datetime(2026, 12, 27, 0, 0, 0, tzinfo=dt.timezone.utc).timestamp())
        wk_sun = get_weekend_event_schedule(sun)
        self.assertEqual(wk_sun["luck"][0], 2.0)
        self.assertEqual(wk_sun["luck"][1] - sun, 24 * 3600)

    def test_merge_event_priority(self) -> None:
        now = 1_700_000_000
        self.assertEqual(merge_event(3.0, now + 1800, 2.0, now + 3600, now), (3.0, now + 1800, "manual"))
        self.assertEqual(merge_event(2.0, now + 1800, 2.0, now + 7200, now), (2.0, now + 7200, "weekend"))

    def test_stores_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = TargetStore(os.path.join(tmp, "targets.json"))
            st.upsert_chat(-100111, "channel", "Issekai News", "issekai_news", True, "administrator", "channel_admin")
            st.upsert_chat(-222, "group", "Guild Chat", None, True, "member", "group_member")
            st.migrate_chat_id(-222, -100999222)
            self.assertEqual({t["chat_id"] for t in st.get_broadcast_targets()}, {-100111, -100999222})

            ams = ActiveMessagesStore(os.path.join(tmp, "active_msgs.json"))
            ams.add_message(-100111, 42, "luck", 2.0, 1_800_001_000, "initial")
            self.assertEqual(ams.count_live_for_kind("luck"), 1)
            ams.update_event_params("luck", 3.0, 1_800_005_000)
            self.assertEqual(ams.list_all()[0]["mult"], 3.0)
            ams.remove(-100111, 42)
            self.assertEqual(ams.count_live_for_kind("luck"), 0)

            ev_store = EventStateStore(os.path.join(tmp, "state.json"))
            tracker = GlobalEventTracker(ev_store, ds_client=None, enable_weekend_schedule=False, announce_on_startup=True)
            t0 = 1_800_000_000
            tracker.ingest_manual_push("luck", 2.0, t0 + 3600)
            started, ended, cur = tracker.evaluate_transitions(t0)
            self.assertEqual(len(started), 1)
            self.assertEqual(ended, [])
            self.assertIn("УДАЧИ", format_status_message(cur, t0, True, True))

            # No duplicate on next poll
            started2, _, _ = tracker.evaluate_transitions(t0 + 20)
            self.assertEqual(started2, [])

    def test_all_ping_member_store_and_invisible_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ms = ChatMembersStore(os.path.join(tmp, "members.json"))
            self.assertTrue(ms.upsert_member(-100555, 101, "alice", "Alice", False))
            self.assertTrue(ms.upsert_member(-100555, 102, None, "Bob", False))
            self.assertFalse(ms.upsert_member(-100555, 999, "some_bot", "Bot", True))  # bots ignored
            self.assertEqual([m["user_id"] for m in ms.list_members(-100555)], [101, 102])
            self.assertEqual([m["user_id"] for m in ms.list_members(-100555, exclude_user_id=101)], [102])
            ms.remove_member(-100555, 102)
            self.assertEqual([m["user_id"] for m in ms.list_members(-100555)], [101])

            # Reload from disk
            ms2 = ChatMembersStore(os.path.join(tmp, "members.json"))
            self.assertEqual([m["user_id"] for m in ms2.list_members(-100555)], [101])

        # Invisible chunking: 12 unique users (+ duplicate) -> 3 chunks (5 + 5 + 2) using zero-width char
        chunks = build_invisible_ping_chunks([1, 2, 3, 4, 5, 5, 6, 7, 8, 9, 10, 11, 12], chunk_size=5)
        self.assertEqual(len(chunks), 3)
        self.assertEqual(chunks[0].count("tg://user?id="), 5)
        self.assertEqual(chunks[1].count("tg://user?id="), 5)
        self.assertEqual(chunks[2].count("tg://user?id="), 2)
        self.assertIn(INVISIBLE_MENTION_CHAR, chunks[0])
        self.assertNotIn("@", chunks[0])

    def test_quick_commands_and_anonymous_admin(self) -> None:
        # /status must be exposed in quick commands for ALL group members, and /all for group admins
        self.assertIn("status", [c["command"] for c in GROUP_MEMBER_COMMANDS])
        admin_cmds = [c["command"] for c in GROUP_ADMIN_COMMANDS]
        self.assertIn("status", admin_cmds)
        self.assertIn("all", admin_cmds)

        # Verify anonymous group admin and linked-channel admin recognition + setMyCommands registration
        calls = []

        class _FakeTG:
            bot_id = 1
            bot_username = "test_bot"

            def call(self, method, payload=None, timeout=10):
                calls.append((method, payload))
                if method == "getChat":
                    return {"ok": True, "result": {"id": -1001, "linked_chat_id": -10099}}
                if method == "getChatMember":
                    return {"ok": True, "result": {"status": "member"}}
                return {"ok": True, "result": True}

            def set_my_commands(self, commands, scope=None):
                calls.append(("setMyCommands", {"commands": commands, "scope": scope}))
                return {"ok": True, "result": True}

        bot = EventBroadcasterBot.__new__(EventBroadcasterBot)
        bot.tg = _FakeTG()
        bot.admin_ids = set()

        # Anonymous admin (sender_chat.id == chat_id)
        self.assertTrue(bot.is_chat_admin(-1001, 1087968824, msg={"sender_chat": {"id": -1001, "type": "supergroup"}}))
        # Linked channel admin (sender_chat.id == linked_chat_id)
        self.assertTrue(bot.is_chat_admin(-1001, 136817688, msg={"sender_chat": {"id": -10099, "type": "channel"}}))
        # Unrelated channel sender must NOT be treated as admin
        self.assertFalse(bot.is_chat_admin(-1001, 136817688, msg={"sender_chat": {"id": -10077, "type": "channel"}}))

        bot.setup_bot_commands()
        scopes = [p["scope"]["type"] for m, p in calls if m == "setMyCommands"]
        self.assertIn("all_group_chats", scopes)
        self.assertIn("all_chat_administrators", scopes)


if __name__ == "__main__":
    unittest.main()
