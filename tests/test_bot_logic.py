import os
import py_compile
import sys
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Ensure imports work even when asyncpg isn't installed in local Windows venv (Docker has it)
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pytz
from utils import (
    KYIV_TZ,
    escape_html,
    get_available_slots,
    kyiv_day_bounds,
    normalize_phone,
    parse_admin_ids,
    to_kyiv,
)


class TestUtils(unittest.TestCase):
    def test_parse_admin_ids(self):
        old = os.environ.get("ADMIN_IDS")
        try:
            os.environ["ADMIN_IDS"] = " 123 , 456,abc,, 789 "
            self.assertEqual(parse_admin_ids(), [123, 456, 789])
            os.environ["ADMIN_IDS"] = ""
            self.assertEqual(parse_admin_ids(), [])
        finally:
            if old is None:
                os.environ.pop("ADMIN_IDS", None)
            else:
                os.environ["ADMIN_IDS"] = old

    def test_normalize_phone(self):
        self.assertEqual(normalize_phone("+38 (099) 123-45-67"), "+38 (099) 123-45-67")
        self.assertEqual(normalize_phone("0991234567"), "0991234567")
        self.assertIsNone(normalize_phone("abc"))
        self.assertIsNone(normalize_phone("12345"))
        self.assertIsNone(normalize_phone("1" * 16))
        self.assertIsNone(normalize_phone(""))

    def test_escape_html(self):
        self.assertEqual(escape_html("<Ivan & Co>"), "&lt;Ivan &amp; Co&gt;")
        self.assertEqual(escape_html(None, "N/A"), "N/A")

    def test_timezone_conversion_and_slots(self):
        target = date(2026, 12, 26)
        # 09:00 UTC in winter (EET, UTC+2) == 11:00 Kyiv
        utc_dt = datetime(2026, 12, 26, 9, 0, tzinfo=pytz.UTC)
        self.assertEqual(to_kyiv(utc_dt).hour, 11)

        existing = [
            SimpleNamespace(
                datetime_start=utc_dt,
                service=SimpleNamespace(duration=60),
            )
        ]
        now_dt = KYIV_TZ.localize(datetime(2026, 12, 26, 9, 0))
        slots = get_available_slots(target, time(10, 0), time(13, 0), 60, existing, now_dt=now_dt)
        # 10:00-11:00 is free; 10:30, 11:00, 11:30 overlap with 11:00-12:00; 12:00-13:00 is free
        self.assertEqual(slots, ["10:00", "12:00"])

    def test_past_slots_filtered_using_kyiv_time(self):
        target = date(2026, 12, 26)
        now_dt = datetime(2026, 12, 26, 10, 15, tzinfo=pytz.UTC)  # 12:15 Kyiv
        slots = get_available_slots(target, time(10, 0), time(14, 0), 30, [], now_dt=now_dt)
        self.assertEqual(slots, ["12:30", "13:00", "13:30"])

    def test_kyiv_day_bounds_aware(self):
        start, end = kyiv_day_bounds(date(2026, 12, 26))
        self.assertIsNotNone(start.tzinfo)
        self.assertIsNotNone(end.tzinfo)
        self.assertLess(start, end)


class TestCompileAndRouterImports(unittest.TestCase):
    def _ensure_mock_sa_async(self):
        # Provide lightweight stubs only if greenlet/asyncpg are absent in local venv (Docker has them)
        fake_sa_async = MagicMock()
        fake_sa_async.AsyncSession = object
        fake_sa_async.create_async_engine = lambda *a, **kw: MagicMock()
        fake_sa_async.async_sessionmaker = lambda *a, **kw: MagicMock()
        return fake_sa_async

    def test_all_python_files_compile(self):
        files = [
            "main.py",
            "middlewares.py",
            "models.py",
            "database.py",
            "crud.py",
            "filters.py",
            "utils.py",
            "tasks.py",
            "admin_router.py",
            "barber_router.py",
            "user_router.py",
        ]
        for fname in files:
            path = PROJECT_ROOT / fname
            self.assertTrue(path.exists(), f"Missing file: {fname}")
            py_compile.compile(str(path), doraise=True)

    def test_routers_import_and_register(self):
        orig_mod = sys.modules.get("sqlalchemy.ext.asyncio")
        sys.modules["sqlalchemy.ext.asyncio"] = self._ensure_mock_sa_async()
        try:
            for mod in ("database", "tasks", "crud", "filters", "middlewares", "admin_router", "barber_router", "user_router"):
                sys.modules.pop(mod, None)
            import admin_router
            import barber_router
            import user_router
            from middlewares import DbSessionMiddleware
            from aiogram import Dispatcher

            dp = Dispatcher()
            dp.update.outer_middleware(DbSessionMiddleware(MagicMock()))
            dp.include_router(admin_router.admin_router)
            dp.include_router(barber_router.barber_router)
            dp.include_router(user_router.router)

            self.assertGreater(len(admin_router.admin_router.message.handlers), 0)
            self.assertGreater(len(admin_router.admin_router.callback_query.handlers), 0)
            self.assertGreater(len(barber_router.barber_router.message.handlers), 0)
            self.assertGreater(len(user_router.router.message.handlers), 0)
            self.assertGreater(len(user_router.router.callback_query.handlers), 0)
        finally:
            if orig_mod is None:
                sys.modules.pop("sqlalchemy.ext.asyncio", None)
            else:
                sys.modules["sqlalchemy.ext.asyncio"] = orig_mod

    def test_scheduler_helpers(self):
        orig_mod = sys.modules.get("sqlalchemy.ext.asyncio")
        sys.modules["sqlalchemy.ext.asyncio"] = self._ensure_mock_sa_async()
        try:
            for mod in ("database", "tasks"):
                sys.modules.pop(mod, None)
            import tasks

            tasks.scheduler.remove_all_jobs()
            fake_bot = MagicMock()
            future_dt = datetime.now(KYIV_TZ) + timedelta(days=2)
            tasks.schedule_appointment_reminders(fake_bot, 777, 111111, future_dt, "Олег")
            self.assertIsNotNone(tasks.scheduler.get_job("reminder_24h_777"))
            self.assertIsNotNone(tasks.scheduler.get_job("reminder_777"))
            tasks.cancel_appointment_reminders(777)
            self.assertIsNone(tasks.scheduler.get_job("reminder_24h_777"))
            self.assertIsNone(tasks.scheduler.get_job("reminder_777"))
        finally:
            if orig_mod is None:
                sys.modules.pop("sqlalchemy.ext.asyncio", None)
            else:
                sys.modules["sqlalchemy.ext.asyncio"] = orig_mod


if __name__ == "__main__":
    unittest.main(verbosity=2)
