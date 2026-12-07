from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.account_manager import AccountManager, DuplicateActiveBindingError, MaxBindingsLimitError
from app.storage import Storage
from app.tg_commands import _on_bind, _on_cancel, _on_register, _on_reply_button, _on_text_reply
from app.tg_sender import reply_keyboard


class AccountAndReplyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="max2tg-regression-")
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "test.sqlite"
        self.storage = Storage(str(self.db), "test-only-encryption-key")
        await self.storage.init()
        self.manager = AccountManager(self.storage, sender=object(), reply_enabled=True)
        self.clients = {}

        def new_client(account_id, **_kwargs):
            client = SimpleNamespace(
                run=AsyncMock(side_effect=asyncio.Event().wait),
                stop=AsyncMock(), send_message=AsyncMock(return_value={"message": {"id": 1}}),
            )
            self.clients[account_id] = client
            return client

        factory = patch("app.account_manager.create_max_client", side_effect=new_client)
        factory.start()
        self.addCleanup(factory.stop)
        self.addAsyncCleanup(self.manager.stop_all)

    async def allow_user(self, user_id=101):
        await self.manager.accept_terms(user_id)
        await self.manager.activate_user(user_id)

    def telegram_update(self, *, user_id=101, args=None, text="", callback=None, admin_id=900):
        message = SimpleNamespace(text=text, caption=None, delete=AsyncMock(return_value=True), reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id), effective_chat=SimpleNamespace(type="private"),
            effective_message=message, message=message, callback_query=callback,
        )
        context = SimpleNamespace(
            bot_data={"account_manager": self.manager, "admin_id": admin_id}, args=args, user_data={},
        )
        return update, context

    async def test_terms_are_required_before_activation_or_binding(self):
        with self.assertRaises(PermissionError):
            await self.manager.activate_user(101)
        with self.assertRaises(PermissionError):
            await self.manager.add_account(101, "fake-token", "fake-device")
        await self.manager.accept_terms(101)
        self.assertFalse(await self.manager.is_user_active(101))

    async def test_registration_validates_then_creates_encrypted_binding(self):
        await self.allow_user()
        update, ctx = self.telegram_update(args=["fake-device", "fake-token", "My MAX"])
        validation = AsyncMock(return_value=True)
        with patch("app.account_manager.validate_max_credentials", new=validation):
            await _on_register(update, ctx)
        validation.assert_awaited_once_with("fake-token", "fake-device")
        update.message.delete.assert_awaited_once()
        (account,) = await self.manager.list_accounts_for_user(101)
        self.assertEqual((account.title, account.max_token, account.max_device_id), ("My MAX", "fake-token", "fake-device"))
        with closing(sqlite3.connect(self.db)) as db:
            stored_token, stored_device = db.execute("SELECT max_token, max_device_id FROM max_accounts").fetchone()
        self.assertNotEqual(stored_token, account.max_token)
        self.assertNotEqual(stored_device, account.max_device_id)

    async def test_rejected_or_unavailable_credentials_do_not_create_bindings(self):
        await self.allow_user()
        for verdict, phrase in ((False, "некорректны"), (None, "временно недоступна")):
            with self.subTest(verdict=verdict):
                update, ctx = self.telegram_update(args=["fake-device", "fake-token", "MAX"])
                with patch("app.account_manager.validate_max_credentials", new=AsyncMock(return_value=verdict)):
                    await _on_register(update, ctx)
                self.assertIn(phrase, update.message.reply_text.await_args.args[0])
        self.assertEqual(await self.manager.list_accounts_for_user(101), [])

    async def test_bind_is_admin_only_and_targets_user_who_accepted_terms(self):
        await self.allow_user(101)
        await self.manager.accept_terms(900)
        args = ["202", "fake-device", "fake-token", "Work"]
        update, ctx = self.telegram_update(args=args)
        admin, admin_ctx = self.telegram_update(user_id=900, args=args)
        validator = AsyncMock(return_value=True)
        with patch("app.account_manager.validate_max_credentials", new=validator):
            await _on_bind(update, ctx)
            validator.assert_not_awaited()
            await _on_bind(admin, admin_ctx)
            self.assertEqual(await self.manager.list_accounts_for_user(202), [])
            await self.allow_user(202)
            await _on_bind(admin, admin_ctx)
        (account,) = await self.manager.list_accounts_for_user(202)
        self.assertEqual(account.title, "Work")
        self.assertEqual(await self.manager.list_accounts_for_user(900), [])

    async def test_duplicate_and_five_binding_limit_are_per_user(self):
        for user_id in (101, 202):
            await self.allow_user(user_id)
        for i in range(5):
            await self.manager.add_account(101, f"token-{i}", f"device-{i}")
        with self.assertRaises(DuplicateActiveBindingError):
            await self.manager.add_account(101, "token-0", "new-device")
        with self.assertRaises(MaxBindingsLimitError):
            await self.manager.add_account(101, "new-token", "new-device")
        await self.manager.add_account(202, "other-token", "other-device")
        self.assertEqual(len(await self.manager.list_accounts_for_user(101)), 5)
        self.assertEqual(len(await self.manager.list_accounts_for_user(202)), 1)

    async def test_only_owner_can_send_or_remove_binding(self):
        await self.allow_user(101)
        await self.allow_user(202)
        account = await self.manager.add_account(101, "fake-token", "fake-device")
        self.assertFalse(await self.manager.send_message(account.id, 202, 42, "hello"))
        self.assertFalse(await self.manager.remove_account(account.id, 202))
        self.clients[account.id].send_message.assert_not_awaited()
        self.assertTrue(await self.manager.remove_account(account.id, 101))
        self.clients[account.id].stop.assert_awaited_once()
        self.assertFalse(await self.manager.send_message(account.id, 101, 42, "hello"))

    async def test_deactivation_stops_only_selected_users_runtimes(self):
        await self.allow_user(101)
        await self.allow_user(202)
        own = await self.manager.add_account(101, "token-one", "device-one")
        other = await self.manager.add_account(202, "token-two", "device-two")
        user, removed = await self.manager.deactivate_user(101)
        self.assertFalse(user.is_active)
        self.assertEqual(removed, 1)
        self.clients[own.id].stop.assert_awaited_once()
        self.clients[other.id].stop.assert_not_awaited()
        self.assertTrue(await self.manager.send_message(other.id, 202, 42, "hello"))

    async def arm_reply(self, account_id, chat_id=-42, is_dm=False):
        data = reply_keyboard(account_id, chat_id, is_dm).inline_keyboard[0][0].callback_data
        query = SimpleNamespace(
            data=data, answer=AsyncMock(),
            message=SimpleNamespace(text="Room <one>", caption=None, reply_text=AsyncMock()),
        )
        update, ctx = self.telegram_update(text="reply text", callback=query)
        await _on_reply_button(update, ctx)
        self.assertIn("Room &lt;one&gt;", query.message.reply_text.await_args.args[0])
        return update, ctx

    async def test_reply_uses_selected_account_once_and_updates_report(self):
        await self.allow_user()
        first = await self.manager.add_account(101, "token-one", "device-one")
        second = await self.manager.add_account(101, "token-two", "device-two")
        update, ctx = await self.arm_reply(second.id)
        await _on_text_reply(update, ctx)
        await _on_text_reply(update, ctx)
        self.clients[first.id].send_message.assert_not_awaited()
        self.clients[second.id].send_message.assert_awaited_once_with(-42, "reply text")
        (today,) = await self.manager.get_daily_report(1)
        self.assertEqual((today.reply_group, today.reply_dm), (1, 0))

    async def test_cancel_does_not_send_or_count_reply(self):
        await self.allow_user()
        account = await self.manager.add_account(101, "fake-token", "fake-device")
        update, ctx = await self.arm_reply(account.id, chat_id=42, is_dm=True)
        await _on_cancel(update, ctx)
        await _on_text_reply(update, ctx)
        self.clients[account.id].send_message.assert_not_awaited()
        (today,) = await self.manager.get_daily_report(1)
        self.assertEqual(today.reply_dm, 0)

    async def test_failed_max_reply_is_not_counted_as_delivered(self):
        await self.allow_user()
        account = await self.manager.add_account(101, "fake-token", "fake-device")
        self.clients[account.id].send_message.return_value = {}
        update, ctx = await self.arm_reply(account.id, chat_id=42, is_dm=True)
        await _on_text_reply(update, ctx)
        self.assertIn("Не удалось", update.message.reply_text.await_args.args[0])
        (today,) = await self.manager.get_daily_report(1)
        self.assertEqual(today.reply_dm, 0)

    async def test_report_has_daily_counts_and_zero_rows_for_empty_days(self):
        with patch("app.storage.app_today", return_value=date(2026, 12, 6)):
            await self.storage.increment_daily_metric("forward_dm", "2026-12-05")
            await self.storage.increment_daily_metric("forward_dm", "2026-12-05")
            await self.storage.increment_daily_metric("reply_group")
            rows = await self.manager.get_daily_report(3)
        self.assertEqual([(r.day, r.forward_dm, r.reply_group) for r in rows], [
            ("2026-12-04", 0, 0), ("2026-12-05", 2, 0), ("2026-12-06", 0, 1),
        ])
