"""Unit tests for Issekai TD Global Events Bot (permissions, schedule, dedupe, combo formatting)."""
from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import member_can_write
from events_monitor import GlobalEventTracker, get_weekend_event_schedule, merge_event
from formatter import format_event_announcement, format_status_message
from storage import EventStateStore, TargetStore


class TestIssekaiEventsBot(unittest.TestCase):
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
        # Saturday 2026-12-26 12:00:00 UTC
        sat = int(dt.datetime(2026, 12, 26, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp())
        wk_sat = get_weekend_event_schedule(sat)
        self.assertEqual(wk_sat["coins"][0], 2.0)
        self.assertEqual(wk_sat["coins"][1] - sat, 12 * 3600)
        self.assertEqual(wk_sat["luck"][0], 1.0)

        # Sunday 2026-12-27 00:00:00 UTC
        sun = int(dt.datetime(2026, 12, 27, 0, 0, 0, tzinfo=dt.timezone.utc).timestamp())
        wk_sun = get_weekend_event_schedule(sun)
        self.assertEqual(wk_sun["luck"][0], 2.0)
        self.assertEqual(wk_sun["luck"][1] - sun, 24 * 3600)
        self.assertEqual(wk_sun["coins"][0], 1.0)

    def test_merge_event_priority(self) -> None:
        now = 1_700_000_000
        m, e, src = merge_event(3.0, now + 1800, 2.0, now + 3600, now)
        self.assertEqual((m, e, src), (3.0, now + 1800, "manual"))
        m2, e2, src2 = merge_event(2.0, now + 1800, 2.0, now + 7200, now)
        self.assertEqual((m2, e2, src2), (2.0, now + 7200, "weekend"))

    def test_target_store_and_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = TargetStore(os.path.join(tmp, "targets.json"))
            st.upsert_chat(-100111, "channel", "Issekai News", "issekai_news", True, "administrator", "channel_admin")
            st.upsert_chat(-222, "group", "Guild Chat", None, True, "member", "group_member")
            st.upsert_chat(-333, "channel", "No Rights", None, False, "administrator", "channel_no_post_rights")
            self.assertEqual(len(st.get_broadcast_targets()), 2)

            st.set_muted(-222, True)
            self.assertEqual(len(st.get_broadcast_targets()), 1)
            st.set_muted(-222, False)
            st.migrate_chat_id(-222, -100999222)
            ids = {t["chat_id"] for t in st.get_broadcast_targets()}
            self.assertEqual(ids, {-100111, -100999222})

    def test_tracker_dedupe_and_combo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ev_store = EventStateStore(os.path.join(tmp, "state.json"))
            tracker = GlobalEventTracker(ev_store, ds_client=None, enable_weekend_schedule=False, announce_on_startup=True)
            t0 = 1_800_000_000
            tracker.ingest_manual_push("coins", 2.0, t0 + 3600)
            tracker.ingest_manual_push("xp", 3.0, t0 + 1800)

            started, ended, cur = tracker.evaluate_transitions(t0)
            self.assertEqual([e["kind"] for e in started], ["coins", "xp"])
            self.assertEqual(ended, [])
            combo_html = format_event_announcement(started, t0)
            self.assertIn("МЕГА-ИВЕНТ", combo_html)
            self.assertIn("Опыт (XP) x3", combo_html)

            # Second evaluation with same data -> ZERO duplicate spam!
            started2, ended2, _ = tracker.evaluate_transitions(t0 + 30)
            self.assertEqual(started2, [])
            self.assertEqual(ended2, [])

            # Extending XP by +30m -> triggers extended notification
            tracker.ingest_manual_push("xp", 3.0, t0 + 3600)
            started3, _, _ = tracker.evaluate_transitions(t0 + 40)
            self.assertEqual(len(started3), 1)
            self.assertEqual(started3[0]["change"], "extended")

            # After expiration -> ended list contains both
            _, ended4, eff4 = tracker.evaluate_transitions(t0 + 4000)
            self.assertEqual(set(ended4), {"coins", "xp"})
            status_html = format_status_message(eff4, t0 + 4000, True)
            self.assertIn("Суббота", status_html)


if __name__ == "__main__":
    unittest.main()
