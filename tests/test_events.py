"""Unit tests for Issekai TD Global Events Bot (custom emoji format, live timer, permissions, schedule, dedupe)."""
from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import time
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
from events_monitor import (
    GlobalEventTracker,
    RobloxGameStatsClient,
    get_day_auto_events,
    get_weekend_event_schedule,
    merge_event,
)
from formatter import (
    EMOJI_COINS_ID,
    EMOJI_GAME_ID,
    EMOJI_LUCK_ID,
    EMOJI_TIME_ID,
    EMOJI_XP_ID,
    build_admin_panel_keyboard,
    build_play_keyboard,
    fmt_countdown_ru,
    fmt_hms,
    format_event_post,
    format_player_dashboard,
    format_status_message,
    parse_update_timer_input,
)
from storage import ActiveMessagesStore, BotSettingsStore, ChatMembersStore, EventStateStore, TargetStore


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
        self.assertEqual(wk_sat["xp"][0], 1.0)

        sun = int(dt.datetime(2026, 12, 27, 0, 0, 0, tzinfo=dt.timezone.utc).timestamp())
        wk_sun = get_weekend_event_schedule(sun)
        self.assertEqual(wk_sun["luck"][0], 2.0)
        self.assertEqual(wk_sun["luck"][1] - sun, 24 * 3600)
        self.assertEqual(wk_sun["coins"][0], 1.0)
        self.assertEqual(wk_sun["xp"][0], 1.0)

        # Weekday random global boosts: 4 events/day on Mon-Fri, >= 1h gap, 100% Luau PRNG parity
        luau_ref = {
            20815: [("xp", 2.0, 6360, 60), ("xp", 2.0, 32580, 30), ("xp", 5.0, 52320, 10), ("xp", 3.0, 79200, 10)],
            20816: [("coins", 2.0, 9360, 50), ("xp", 2.0, 32520, 40), ("coins", 2.0, 49920, 50), ("coins", 2.0, 66960, 50)],
            20819: [("luck", 5.0, 11400, 2), ("xp", 2.0, 25260, 40), ("luck", 3.0, 52980, 10), ("luck", 3.0, 68520, 15)],
        }
        for day_idx, expected in luau_ref.items():
            evs = get_day_auto_events(day_idx)
            self.assertEqual(len(evs), 4)
            day0 = day_idx * 86400
            got = [(e["kind"], e["mult"], e["start_time"] - day0, (e["end_time"] - e["start_time"]) // 60) for e in evs]
            self.assertEqual(got, expected)

        # Verify >= 3600s gap across 60 consecutive days (including midnight crossings between weekdays)
        prev_end = None
        for d in range(20800, 20860):
            evs = get_day_auto_events(d)
            dow = (d + 4) % 7
            if dow in (1, 2, 3, 4, 5):
                self.assertEqual(len(evs), 4)
                for idx, e in enumerate(evs):
                    if prev_end is not None and (idx > 0 or ((d - 1 + 4) % 7) in (1, 2, 3, 4, 5)):
                        self.assertGreaterEqual(e["start_time"] - prev_end, 3600)
                    prev_end = e["end_time"]
            else:
                self.assertEqual(len(evs), 1)
                prev_end = evs[-1]["end_time"]

        # Mid-event lookup returns the active weekday boost cleanly
        day0_20815 = 20815 * 86400
        wk_mid = get_weekend_event_schedule(day0_20815 + 52320 + 60)
        self.assertEqual(wk_mid["xp"][0], 5.0)
        self.assertEqual(wk_mid["xp"][1], day0_20815 + 52320 + 600)
        self.assertEqual(wk_mid["coins"][0], 1.0)
        self.assertEqual(wk_mid["luck"][0], 1.0)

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

    def test_settings_store_update_timer_parser_and_photo_event_flow(self) -> None:
        now = int(dt.datetime(2026, 12, 24, 10, 0, 0, tzinfo=dt.timezone.utc).timestamp())

        # Relative timer parser
        ts_rel, title_rel, err_rel = parse_update_timer_input("2д 5ч 30м - Новогодний Рейд", now)
        self.assertIsNone(err_rel)
        self.assertEqual(ts_rel, now + 2 * 86400 + 5 * 3600 + 30 * 60)
        self.assertEqual(title_rel, "Новогодний Рейд")

        # Absolute date parser with explicit UTC+5
        ts_abs, title_abs, err_abs = parse_update_timer_input("31.12.2026 20:00 UTC+5 - Новый Год", now)
        self.assertIsNone(err_abs)
        expected_abs = int(dt.datetime(2026, 12, 31, 15, 0, 0, tzinfo=dt.timezone.utc).timestamp())
        self.assertEqual(ts_abs, expected_abs)
        self.assertEqual(title_abs, "Новый Год")

        # Clear timer
        ts_clr, _, err_clr = parse_update_timer_input("сброс", now)
        self.assertIsNone(err_clr)
        self.assertEqual(ts_clr, 0)

        # Countdown formatting (natural Russian pluralization)
        self.assertEqual(fmt_countdown_ru(2 * 86400 + 3 * 3600 + 15 * 60), "2 дня и 3 часа")
        self.assertEqual(fmt_countdown_ru(7830), "2 часа и 10 минут")

        # Dashboard formatting
        dash = format_player_dashboard(
            online_playing=128,
            active_map={"luck": {"mult": 2.0, "end_time": now + 3665}},
            now_ts=now,
            update_timer={"end_time": now + 90000, "title": "Новогодний Рейд"},
            use_custom_emoji=False,
        )
        self.assertIn("128 игроков", dash)
        self.assertIn("Х2 Удача", dash)
        self.assertIn("1:01:05", dash)
        self.assertIn("<blockquote>", dash)
        self.assertIn("Новогодний Рейд", dash)
        self.assertIn("1 день и 1 час", dash)

        with tempfile.TemporaryDirectory() as tmp:
            settings = BotSettingsStore(os.path.join(tmp, "settings.json"))
            self.assertIsNone(settings.get_event_photo())
            settings.set_event_photo("AgACAgIAAxkBA_test_photo")
            settings.set_update_timer(now + 7200, "Christmas Raid")

            # Reload from disk
            settings2 = BotSettingsStore(os.path.join(tmp, "settings.json"))
            self.assertEqual(settings2.get_event_photo(), "AgACAgIAAxkBA_test_photo")
            self.assertEqual(settings2.get_update_timer()["title"], "Christmas Raid")

            # End-to-end bot flow: creator admin panel vs player DM + photo event post + caption live timer
            sent = []

            class _MockTG:
                bot_id = 99
                bot_username = "issekai_bot"
                custom_emoji_text_ok = False
                custom_emoji_btn_ok = False

                def send_html(self, chat_id, text, reply_markup=None, **kw):
                    sent.append(("sendMessage", chat_id, text, reply_markup))
                    return {"ok": True, "result": {"message_id": len(sent)}}

                def send_photo(self, chat_id, photo, caption, reply_markup=None, **kw):
                    sent.append(("sendPhoto", chat_id, photo, caption, reply_markup))
                    return {"ok": True, "result": {"message_id": len(sent)}}

                def edit_html(self, chat_id, message_id, text, reply_markup=None, **kw):
                    sent.append(("editMessageText", chat_id, message_id, text, reply_markup))
                    return {"ok": True, "result": True}

                def edit_caption(self, chat_id, message_id, caption, reply_markup=None):
                    sent.append(("editMessageCaption", chat_id, message_id, caption, reply_markup))
                    return {"ok": True, "result": True}

                def answer_callback_query(self, cb_id, text=None, show_alert=False):
                    sent.append(("answerCallbackQuery", cb_id, text))
                    return {"ok": True, "result": True}

            class _MockStats:
                def get_online_stats(self, force=False):
                    return {"ok": True, "playing": 77}

                def get_roblox_events(self, force=False):
                    return []

                def get_next_roblox_event(self, force=False):
                    return None

            bot = EventBroadcasterBot.__new__(EventBroadcasterBot)
            bot.tg = _MockTG()
            bot.targets = TargetStore(os.path.join(tmp, "targets.json"))
            bot.state_store = EventStateStore(os.path.join(tmp, "state.json"))
            bot.active_msgs = ActiveMessagesStore(os.path.join(tmp, "active.json"))
            bot.members = ChatMembersStore(os.path.join(tmp, "members.json"))
            bot.settings = settings2
            bot.game_stats = _MockStats()
            bot.tracker = GlobalEventTracker(bot.state_store, ds_client=None, enable_weekend_schedule=False)
            bot.admin_ids = {555}
            bot.game_url = "https://www.roblox.com/games/75491047518678"
            bot.tz_offset_hours = 3
            bot.timer_min_interval = 5
            bot._stop = __import__("threading").Event()
            bot._broadcast_lock = __import__("threading").Lock()
            bot._last_ping_at = {}
            bot._admin_pending_action = {}

            # 1) Creator writes in DM -> gets Admin Panel with inline buttons
            bot.handle_message({"chat": {"id": 555, "type": "private"}, "from": {"id": 555}, "text": "привет"})
            self.assertEqual(sent[-1][0], "sendMessage")
            self.assertIn("Админ-панель", sent[-1][2])
            self.assertEqual(sent[-1][3], build_admin_panel_keyboard(has_photo=True, has_manual_timer=True))

            # 2) Creator clicks "Изменить фото" -> sends new photo -> saved!
            bot.handle_callback_query({
                "id": "cb1",
                "data": "admin:set_photo",
                "from": {"id": 555},
                "message": {"chat": {"id": 555, "type": "private"}, "message_id": 1},
            })
            bot.handle_message({
                "chat": {"id": 555, "type": "private"},
                "from": {"id": 555},
                "photo": [{"file_id": "small_id"}, {"file_id": "new_hd_photo_id"}],
            })
            self.assertEqual(bot.settings.get_event_photo(), "new_hd_photo_id")

            # 3) Regular player writes in DM -> gets Photo + Online (77 игроков) + Events + Update Timer + Play Button
            bot.handle_message({"chat": {"id": 999, "type": "private"}, "from": {"id": 999}, "text": "/start"})
            self.assertEqual(sent[-1][0], "sendPhoto")
            self.assertEqual(sent[-1][2], "new_hd_photo_id")
            self.assertIn("Онлайн: <b>77 игроков</b>", sent[-1][3])
            self.assertIn("Christmas Raid", sent[-1][3])
            self.assertEqual(sent[-1][4]["inline_keyboard"][0][0]["url"], bot.game_url)

            # 4) Event post with photo -> live timer tick uses editMessageCaption!
            now_real = int(time.time())
            bot._send_event_to_chat(-100123, "luck", 2.0, now_real + 600, now_real)
            self.assertEqual(sent[-1][0], "sendPhoto")
            self.assertEqual(sent[-1][2], "new_hd_photo_id")
            rec = bot.active_msgs.list_all()[0]
            self.assertTrue(rec["has_photo"])
            # Force next_edit_at into the past and mutate last_text so tick edits caption
            bot.active_msgs.mark_edited(-100123, rec["message_id"], "old_caption", 0.0)
            bot._timer_tick_once()
            self.assertEqual(sent[-1][0], "editMessageCaption")

    def test_roblox_virtual_events_picker(self) -> None:
        now = int(dt.datetime(2026, 12, 24, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp())
        sample_items = [
            {
                "id": "10",
                "title": "Cancelled Update",
                "displayTitle": "Cancelled Update",
                "eventStatus": "cancelled",
                "eventTime": {"startUtc": "2026-12-25T12:00:00Z", "endUtc": "2026-12-26T12:00:00Z"},
            },
            {
                "id": "12",
                "title": "Internal Part 2",
                "displayTitle": "2027 EVENT (PART 2)!",
                "eventStatus": "active",
                "eventTime": {"startUtc": "2026-12-27T18:00:00Z", "endUtc": "2026-12-30T18:00:00Z"},
            },
            {
                "id": "11",
                "title": "Internal Part 1",
                "displayTitle": "2027 EVENT (PART 1)!",
                "eventStatus": "active",
                "eventTime": {"startUtc": "2026-12-25T16:00:00Z", "endUtc": "2026-12-26T16:00:00Z"},
            },
        ]
        # Must ignore cancelled events and return all upcoming events chronologically!
        evs = RobloxGameStatsClient.extract_roblox_events(sample_items, now)
        self.assertEqual(len(evs), 2)
        self.assertEqual(evs[0]["title"], "2027 EVENT (PART 1)!")
        self.assertEqual(evs[1]["title"], "2027 EVENT (PART 2)!")

        dash = format_player_dashboard(50, {}, now, evs, use_custom_emoji=False)
        self.assertIn("50 игроков", dash)
        self.assertIn("Активных событий нет", dash)
        self.assertIn("<blockquote><b>🚀 2027 EVENT (PART 1)!</b>", dash)
        self.assertIn("<blockquote><b>🚀 2027 EVENT (PART 2)!</b>", dash)
        self.assertIn("До обновления — <b>1 день и 4 часа</b>", dash)

        # Currently running Roblox event
        running_only = [
            {
                "id": "13",
                "displayTitle": "New Year Raid",
                "eventStatus": "active",
                "eventTime": {"startUtc": "2026-12-24T10:00:00Z", "endUtc": "2026-12-24T20:00:00Z"},
            }
        ]
        picked_active = RobloxGameStatsClient.extract_roblox_events(running_only, now)
        self.assertEqual(len(picked_active), 1)
        self.assertEqual(picked_active[0]["state"], "active")
        dash2 = format_player_dashboard(1, {}, now, picked_active, use_custom_emoji=False)
        self.assertIn("1 игрок", dash2)
        self.assertIn("<blockquote><b>🚀 New Year Raid</b>", dash2)
        self.assertIn("Идёт сейчас", dash2)

    def test_daily_9msk_game_broadcast_schedule_and_send(self) -> None:
        msk = dt.timezone(dt.timedelta(hours=3))
        # Before 09:00 MSK -> must wait, do not fire
        t_before = dt.datetime(2026, 12, 26, 8, 59, 30, tzinfo=msk)
        fire, day, wait_sec = EventBroadcasterBot._should_fire_daily_game(t_before, "")
        self.assertFalse(fire)
        self.assertEqual(day, "2026-12-26")
        self.assertAlmostEqual(wait_sec, 30.0, delta=0.5)

        # At 09:00:10 MSK and not sent today -> must fire!
        t_at = dt.datetime(2026, 12, 26, 9, 0, 10, tzinfo=msk)
        fire2, day2, _ = EventBroadcasterBot._should_fire_daily_game(t_at, "2026-12-25")
        self.assertTrue(fire2)
        self.assertEqual(day2, "2026-12-26")

        # Already sent today -> must NOT fire again (restart dedupe)
        fire3, _, wait_next = EventBroadcasterBot._should_fire_daily_game(t_at, "2026-12-26")
        self.assertFalse(fire3)
        self.assertGreater(wait_next, 23 * 3600)

        # Started late in the day (18:20 MSK) -> must NOT spam immediately; waits for tomorrow 09:00 MSK
        t_late = dt.datetime(2026, 12, 26, 18, 20, 0, tzinfo=msk)
        fire4, _, wait_tom = EventBroadcasterBot._should_fire_daily_game(t_late, "")
        self.assertFalse(fire4)
        self.assertAlmostEqual(wait_tom, 14 * 3600 + 40 * 60, delta=2.0)

        # Broadcast to all active non-muted chats with photo + Play button + Refresh button
        with tempfile.TemporaryDirectory() as tmp:
            settings = BotSettingsStore(os.path.join(tmp, "settings.json"))
            settings.set_event_photo("daily_photo_id")
            settings.set_last_daily_game_date("2026-12-26")
            self.assertEqual(
                BotSettingsStore(os.path.join(tmp, "settings.json")).get_last_daily_game_date(),
                "2026-12-26",
            )

            targets = TargetStore(os.path.join(tmp, "targets.json"))
            targets.upsert_chat(-1001, "supergroup", "Main Group", None, True, "administrator", "ok")
            targets.upsert_chat(-1002, "channel", "News Channel", "news", True, "administrator", "ok")
            targets.upsert_chat(-1003, "supergroup", "Muted Group", None, True, "member", "ok")
            targets.set_muted(-1003, True)

            sent = []

            class _MockTG:
                custom_emoji_text_ok = False
                custom_emoji_btn_ok = False

                def send_photo(self, chat_id, photo, caption, reply_markup=None, **kw):
                    sent.append(("sendPhoto", chat_id, photo, caption, reply_markup))
                    return {"ok": True, "result": {"message_id": len(sent)}}

                def send_html(self, chat_id, text, reply_markup=None, **kw):
                    sent.append(("sendMessage", chat_id, text, reply_markup))
                    return {"ok": True, "result": {"message_id": len(sent)}}

            class _MockStats:
                def get_online_stats(self, force=False):
                    return {"ok": True, "playing": 42}

                def get_roblox_events(self, force=False):
                    return []

            bot = EventBroadcasterBot.__new__(EventBroadcasterBot)
            bot.tg = _MockTG()
            bot.targets = targets
            bot.state_store = EventStateStore(os.path.join(tmp, "state.json"))
            bot.members = ChatMembersStore(os.path.join(tmp, "members.json"))
            bot.settings = settings
            bot.game_stats = _MockStats()
            bot.tracker = GlobalEventTracker(bot.state_store, ds_client=None, enable_weekend_schedule=False)
            bot.game_url = "https://www.roblox.com/games/75491047518678"
            bot._broadcast_lock = __import__("threading").Lock()

            ok_c, fail_c = bot.broadcast_game_dashboard(force_stats=True)
            self.assertEqual((ok_c, fail_c), (2, 0))
            self.assertEqual({s[1] for s in sent}, {-1001, -1002})
            self.assertTrue(all(s[0] == "sendPhoto" and s[2] == "daily_photo_id" and "42 игрока" in s[3] for s in sent))


if __name__ == "__main__":
    unittest.main()
