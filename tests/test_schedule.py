"""Scheduler: next-run maths, validation, firing, missed honesty."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aura.core import Store, execute_tool
from aura.schedule import next_run, validate_spec

BERLIN = "Europe/Berlin"
# 2026-12-22 is a Tuesday.
TUE_MORNING = datetime(2026, 12, 22, 7, 0, tzinfo=timezone.utc)  # 08:00 Berlin


def spec(**kw):
    base = {"kind": "reminder", "text": "Podcast", "timezone": BERLIN}
    base.update(kw)
    return validate_spec(base)


class NextRunTests(unittest.TestCase):
    def test_daily_later_today_and_tomorrow(self):
        daily = spec(repeat="daily", time="08:54")
        nxt = next_run(daily, TUE_MORNING)
        self.assertEqual(nxt, datetime(2026, 12, 22, 7, 54, tzinfo=timezone.utc))
        after = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
        self.assertEqual(next_run(daily, after),
                         datetime(2026, 12, 23, 7, 54, tzinfo=timezone.utc))

    def test_weekdays_skips_weekend(self):
        # Friday 2026-12-25 10:00 Berlin -> next weekday Mon 2026-12-28.
        fri = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
        nxt = next_run(spec(repeat="weekdays", time="08:54"), fri)
        self.assertEqual(nxt, datetime(2026, 12, 28, 7, 54, tzinfo=timezone.utc))

    def test_weekly_weekday(self):
        # Next Monday (0) after Tuesday 2026-12-22.
        nxt = next_run(spec(repeat="weekly", time="09:00", weekday=0), TUE_MORNING)
        self.assertEqual(nxt, datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc))

    def test_once_future_and_past(self):
        once = spec(repeat="once", run_at="2026-12-24T09:00:00+01:00")
        self.assertEqual(next_run(once, TUE_MORNING),
                         datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc))
        past = spec(repeat="once", run_at="2026-12-20T09:00:00+01:00")
        self.assertIsNone(next_run(past, TUE_MORNING))

    def test_interval(self):
        nxt = next_run(spec(repeat="interval", interval_minutes=30), TUE_MORNING)
        self.assertEqual(nxt, TUE_MORNING + timedelta(minutes=30))

    def test_dst_keeps_wall_clock(self):
        # DST starts Sun 2027-03-28 in Berlin; daily 08:54 stays 08:54
        # local, so UTC shifts from 07:54 to 06:54.
        daily = spec(repeat="daily", time="08:54")
        sat = datetime(2027, 3, 27, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(next_run(daily, sat),
                         datetime(2027, 3, 28, 6, 54, tzinfo=timezone.utc))


class ValidationTests(unittest.TestCase):
    def test_bad_specs_refused(self):
        for bad in (
            {"repeat": "daily", "time": "25:99"},
            {"repeat": "weekly", "time": "09:00"},  # no weekday
            {"repeat": "interval", "interval_minutes": 1},  # too frequent
            {"repeat": "once"},  # no run_at
            {"repeat": "daily", "time": "09:00", "timezone": "Mars/Olympus"},
            {"repeat": "daily", "time": "09:00", "kind": "payment"},
            {"repeat": "daily", "time": "09:00", "text": "  "},
        ):
            with self.assertRaises(ValueError, msg=str(bad)):
                spec(**bad)


class StoreScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "data.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_and_fire_reminder(self):
        job = self.store.create_schedule(
            {"text": "Podcast", "repeat": "daily", "time": "08:54",
             "timezone": BERLIN}, now=TUE_MORNING)
        self.assertTrue(job["enabled"])
        due = datetime.fromisoformat(job["next_run_at"])
        self.assertEqual(self.store.tick_schedules(now=TUE_MORNING), [])
        events = self.store.tick_schedules(now=due + timedelta(seconds=30))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "fired")
        after = self.store.list_schedules()[0]
        self.assertEqual(after["runs"], 1)
        self.assertGreater(after["next_run_at"], job["next_run_at"])

    def test_missed_when_server_off_unless_fire_late(self):
        job = self.store.create_schedule(
            {"text": "Podcast", "repeat": "daily", "time": "08:54",
             "timezone": BERLIN}, now=TUE_MORNING)
        due = datetime.fromisoformat(job["next_run_at"])
        events = self.store.tick_schedules(now=due + timedelta(hours=3))
        self.assertEqual(events[0]["status"], "missed")
        self.assertEqual(self.store.list_schedules()[0]["runs"], 0)

        late = self.store.create_schedule(
            {"text": "Late ok", "repeat": "interval", "interval_minutes": 30,
             "fire_late": True}, now=TUE_MORNING)
        due2 = datetime.fromisoformat(late["next_run_at"])
        events = self.store.tick_schedules(now=due2 + timedelta(hours=2))
        self.assertEqual(events[0]["status"], "fired")

    def test_subagent_job_creates_approval_card_only(self):
        job = self.store.create_schedule(
            {"text": "Research Nebius", "kind": "subagent",
             "repeat": "interval", "interval_minutes": 60}, now=TUE_MORNING)
        due = datetime.fromisoformat(job["next_run_at"])
        events = self.store.tick_schedules(now=due)
        self.assertEqual(events[0]["status"], "approval_card_created")
        subs = self.store.data["subagents"]
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["status"], "pending_approval")
        self.assertEqual(subs[0]["result"], "")  # nothing ran

    def test_once_disables_and_past_refused(self):
        with self.assertRaises(ValueError):
            self.store.create_schedule(
                {"text": "Old", "repeat": "once",
                 "run_at": "2026-12-20T09:00:00+01:00"}, now=TUE_MORNING)
        job = self.store.create_schedule(
            {"text": "Once", "repeat": "once",
             "run_at": "2026-12-22T09:00:00+01:00"}, now=TUE_MORNING)
        due = datetime.fromisoformat(job["next_run_at"])
        self.store.tick_schedules(now=due)
        after = self.store.list_schedules()[0]
        self.assertFalse(after["enabled"])
        self.assertIsNone(after["next_run_at"])

    def test_disable_enable_delete_and_tools(self):
        out = execute_tool(self.store, "schedule_reminder",
                           {"text": "Gym", "repeat": "daily", "time": "18:00"})
        self.assertIn("Scheduled reminder", out)
        self.assertIn("only while this server is running", out)
        job = self.store.list_schedules()[0]
        self.store.set_schedule_enabled(job["id"], False)
        due = datetime.fromisoformat(job["next_run_at"])
        self.assertEqual(self.store.tick_schedules(now=due + timedelta(minutes=1)), [])
        self.store.set_schedule_enabled(job["id"], True, now=TUE_MORNING)
        self.assertTrue(self.store.list_schedules()[0]["enabled"])
        self.assertIn("Gym", execute_tool(self.store, "list_schedules", {}))
        self.assertIn("cancelled", execute_tool(
            self.store, "cancel_schedule", {"schedule_id": job["id"]}))
        self.assertEqual(self.store.list_schedules(), [])

    def test_persistence_roundtrip(self):
        self.store.create_schedule(
            {"text": "Podcast", "repeat": "daily", "time": "08:54"},
            now=TUE_MORNING)
        reloaded = Store(Path(self.tmp.name) / "data.json")
        self.assertEqual(len(reloaded.list_schedules()), 1)
        self.assertEqual(reloaded.stats()["schedules_active"], 1)


if __name__ == "__main__":
    unittest.main()
