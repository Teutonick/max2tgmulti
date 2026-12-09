import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.error import TelegramError
from yarl import URL

from app.max_client import MaxClient
from app.max_media import MediaDestinationError, PublicMediaResolver, checked_media_url
from app.tg_commands import _on_bind, _on_register, _remove_credentials_message


class CredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_before_checks_even_for_incomplete_command(self):
        for handler in (_on_register, _on_bind):
            with self.subTest(handler=handler.__name__):
                message = SimpleNamespace(delete=AsyncMock(return_value=True))
                update = SimpleNamespace(message=message, effective_chat=SimpleNamespace(type="private"))
                with patch("app.tg_commands._ensure_terms_accepted", new_callable=AsyncMock) as terms:
                    async def terms_after_deletion(*args):
                        message.delete.assert_awaited_once()
                        return False
                    terms.side_effect = terms_after_deletion
                    await handler(update, SimpleNamespace(args=["placeholder"]))
                    terms.assert_awaited_once()

    async def test_failed_delete_stops_binding_without_quoting(self):
        for handler in (_on_register, _on_bind):
            with self.subTest(handler=handler.__name__):
                message = SimpleNamespace(
                    delete=AsyncMock(side_effect=TelegramError("Delete failed")),
                    reply_text=AsyncMock(),
                )
                update = SimpleNamespace(message=message, effective_chat=SimpleNamespace(type="private"))
                with patch("app.tg_commands._ensure_terms_accepted", new_callable=AsyncMock) as terms:
                    await handler(update, SimpleNamespace(args=["placeholder"]))
                    terms.assert_not_called()
                self.assertIs(message.reply_text.await_args.kwargs["do_quote"], False)

    async def test_no_arguments_does_not_delete_help_command(self):
        message = SimpleNamespace(delete=AsyncMock())
        self.assertTrue(await _remove_credentials_message(SimpleNamespace(message=message), SimpleNamespace(args=[])))
        message.delete.assert_not_awaited()


class MediaTests(unittest.IsolatedAsyncioTestCase):
    def test_only_trusted_https_hosts(self):
        for value in ("https://i.oneme.ru/image", "https://maxvd123.okcdn.ru/video"):
            self.assertEqual(checked_media_url(URL(value)), URL(value))
        for value in ("http://i.oneme.ru/", "https://i.oneme.ru:8443/", "https://example.com/"):
            with self.subTest(value=value), self.assertRaises(MediaDestinationError):
                checked_media_url(URL(value))

    async def test_resolver_rejects_nonpublic_answers(self):
        resolver = PublicMediaResolver()
        try:
            for address in ("127.0.0.1", "10.0.0.1", "fc00::1"):
                results = [{"host": "8.8.8.8"}, {"host": address}]
                with patch("aiohttp.resolver.ThreadedResolver.resolve", new=AsyncMock(return_value=results)):
                    with self.assertRaises(OSError):
                        await resolver.resolve("i.oneme.ru")
            public = [{"host": "8.8.8.8"}]
            with patch("aiohttp.resolver.ThreadedResolver.resolve", new=AsyncMock(return_value=public)):
                self.assertEqual(await resolver.resolve("i.oneme.ru"), public)
        finally:
            await resolver.close()

    async def _fetch(self, location, chunks=(), cap=5):
        async def iter_chunks(_):
            for chunk in chunks:
                yield chunk

        redirect = MagicMock()
        redirect.__aenter__.return_value = SimpleNamespace(status=302, headers={"Location": location})
        response = MagicMock()
        response.__aenter__.return_value = SimpleNamespace(
            status=200, headers={}, content=SimpleNamespace(iter_chunked=iter_chunks),
        )
        with patch("app.max_client.aiohttp.ClientSession") as session_type:
            fake_session = SimpleNamespace(get=MagicMock(side_effect=[redirect, response]))
            session_type.return_value.__aenter__.return_value = fake_session
            client = object.__new__(MaxClient)
            client.account_id = 1
            result = await client.download_file("https://i.oneme.ru/file", max_bytes=cap)
            return result, fake_session.get.call_args_list

    async def test_redirect_is_checked_before_network_request(self):
        with self.assertLogs("app.max_client", level="WARNING") as logs:
            result, calls = await self._fetch("https://example.com/private-signature")
        self.assertIsNone(result)
        self.assertEqual(len(calls), 1)
        message = " ".join(logs.output)
        self.assertIn("stage=redirect_1 host=example.com reason=host_not_allowed", message)
        self.assertNotIn("private-signature", message)

    async def test_initial_media_rejection_logs_no_secrets(self):
        client = object.__new__(MaxClient)
        client.account_id = 1
        with patch("app.max_client.aiohttp.ClientSession") as session_type:
            with self.assertLogs("app.max_client", level="WARNING") as logs:
                result = await client.download_file(
                    "https://private-user:private-password@i.oneme.ru/private-path?sig=private-query"
                )
        self.assertIsNone(result)
        session_type.assert_not_called()
        message = " ".join(logs.output)
        self.assertIn("stage=initial host=i.oneme.ru reason=url_has_credentials", message)
        self.assertNotIn("private-", message)

    async def test_trusted_redirect_tls_and_stream_limit(self):
        result, calls = await self._fetch("/other", (b"abc",))
        self.assertEqual(result, b"abc")
        self.assertEqual([str(call.args[0]) for call in calls], [
            "https://i.oneme.ru/file", "https://i.oneme.ru/other",
        ])
        for call in calls:
            self.assertIs(call.kwargs["allow_redirects"], False)
            self.assertIs(call.kwargs.get("ssl", True), True)
        with self.assertLogs("app.max_client", level="WARNING"):
            result, _ = await self._fetch("/other", (b"abc", b"def"))
        self.assertIsNone(result)
