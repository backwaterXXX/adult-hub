"""A cold Telegram client must warm its entity cache before a numeric channel resolves.

Telethon knows a channel's access hash only from the session entity cache, so right after a
resolver restart the first stream for a numeric ref failed with "Could not find the input
entity" (seen at 02:13, 03:13 and 07:00 UTC). These tests pin the one-off dialog warm-up.
"""

import unittest
from types import SimpleNamespace

from resolver.providers import telegram_message_cache as cache


class FakeClient:
    """Client double: get_entity fails like a cold Telethon client until dialogs are read."""

    def __init__(self, *, unknown_refs=(), message=None, dialogs_error=None,
                 archived_error=None):
        self.unknown_refs = set(unknown_refs)
        self.message = message
        self.dialogs_error = dialogs_error
        self.archived_error = archived_error
        self.dialogs_calls = []
        self.entity_calls = []
        self._account_id = "default"

    async def get_dialogs(self, limit=None, archived=None):
        self.dialogs_calls.append((limit, archived))
        if self.dialogs_error is not None:
            raise self.dialogs_error
        if archived is True and self.archived_error is not None:
            raise self.archived_error
        self.unknown_refs.clear()
        return []

    async def get_entity(self, ref):
        # _entity_ref() turns numeric channel refs into ints before calling Telegram.
        self.entity_calls.append(str(ref))
        if str(ref) in self.unknown_refs:
            raise ValueError(f"Could not find the input entity for {ref} (PeerChannel)")
        return ("entity", str(ref))

    async def get_messages(self, entity, ids=None):
        return self.message


class WarmUpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cache._ENTITY_CACHE.clear()
        cache._MESSAGE_CACHE.clear()
        cache._DIALOG_WARMED.clear()
        cache._DEEP_WARMED.clear()
        self.addCleanup(setattr, cache, "_ENTITY_RETRY_DELAY", cache._ENTITY_RETRY_DELAY)
        cache._ENTITY_RETRY_DELAY = 0

    @staticmethod
    def _warmed_folders(client):
        return [archived for _limit, archived in client.dialogs_calls]

    async def test_unknown_entity_warms_dialogs_and_retries(self):
        client = FakeClient(unknown_refs={"-1001618765010"})

        entity = await cache._resolve_channel_entity(client, "-1001618765010", "acc:default")

        self.assertEqual(entity, ("entity", "-1001618765010"))
        self.assertEqual(self._warmed_folders(client), [False, True])
        self.assertEqual({limit for limit, _archived in client.dialogs_calls},
                         {cache._DIALOG_WARMUP_LIMIT})
        self.assertEqual(client.entity_calls, ["-1001618765010", "-1001618765010"])

    async def test_archived_channels_are_warmed_too(self):
        client = FakeClient(unknown_refs={"-1001"})

        await cache._resolve_channel_entity(client, "-1001", "acc:default")

        self.assertEqual(self._warmed_folders(client), [False, True])

    async def test_a_failing_archived_folder_still_warms_the_main_list(self):
        client = FakeClient(unknown_refs={"-1001"}, archived_error=RuntimeError("no archive"))

        entity = await cache._resolve_channel_entity(client, "-1001", "acc:default")

        self.assertEqual(entity, ("entity", "-1001"))
        self.assertEqual(self._warmed_folders(client), [False, True])

    async def test_an_unknown_channel_is_deep_scanned_and_retried_before_failing(self):
        class NeverCachedClient(FakeClient):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.deep_calls = []

            async def get_dialogs(self, limit=None, archived=None):
                self.dialogs_calls.append((limit, archived))
                return []

            async def iter_dialogs(self, limit=None, archived=None):
                self.deep_calls.append((limit, archived))
                return
                yield  # unreachable: the yield makes iter_dialogs a generator

        client = NeverCachedClient(unknown_refs={"-1001"})

        with self.assertRaises(ValueError):
            await cache._resolve_channel_entity(client, "-1001", "acc:default")

        # Initial try, two warm-up retries, then one more after the deep scan.
        self.assertEqual(len(client.entity_calls), 4)
        # Both dialog folders were deep-scanned before the ref was declared dead.
        self.assertEqual([archived for _limit, archived in client.deep_calls], [False, True])

    async def test_a_channel_beyond_the_warmup_window_is_found_by_the_deep_scan(self):
        class DeepClient(FakeClient):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.deep_calls = []

            async def get_dialogs(self, limit=None, archived=None):
                # The channel is beyond the warm-up window: reading the newest
                # dialogs does not reach it, so the ref stays uncached.
                self.dialogs_calls.append((limit, archived))
                return []

            async def iter_dialogs(self, limit=None, archived=None):
                self.deep_calls.append((limit, archived))
                # Walking the account's dialogs warms the client's entity
                # cache as a side effect; the channel sits far down the list.
                self.unknown_refs.clear()
                yield SimpleNamespace(entity=SimpleNamespace(id=1618765010))

        client = DeepClient(unknown_refs={"-1001618765010"})

        entity = await cache._resolve_channel_entity(client, "-1001618765010", "acc:default")

        self.assertEqual(entity, ("entity", "-1001618765010"))
        # The scan stops at the matching dialog in the first folder.
        self.assertEqual([archived for _limit, archived in client.deep_calls], [False])

    async def test_warmup_runs_once_per_cooldown_window(self):
        client = FakeClient(unknown_refs={"-1001", "-1002"})

        await cache._resolve_channel_entity(client, "-1001", "acc:default")
        await cache._resolve_channel_entity(client, "-1002", "acc:default")

        self.assertEqual(self._warmed_folders(client), [False, True])

    async def test_warmup_runs_again_after_the_cooldown(self):
        client = FakeClient(unknown_refs={"-1001"})
        cache._DIALOG_WARMED["acc:default"] = cache.time.monotonic() - cache._DIALOG_WARMUP_COOLDOWN - 1

        await cache._resolve_channel_entity(client, "-1001", "acc:default")

        self.assertEqual(self._warmed_folders(client), [False, True])

    async def test_unrelated_value_error_is_not_warmed_and_propagates(self):
        class MissingChannelClient(FakeClient):
            async def get_entity(self, ref):
                raise ValueError("Channel not authorized: '-1001'")

        client = MissingChannelClient()

        with self.assertRaises(ValueError) as raised:
            await cache._resolve_channel_entity(client, "-1001", "acc:default")

        self.assertIn("not authorized", str(raised.exception))
        self.assertEqual(client.dialogs_calls, [])

    async def test_failed_warmup_still_reports_the_original_error(self):
        # The warm-up itself fails, so the channel stays unresolvable: the caller must see
        # the original entity error, not the warm-up failure.
        client = FakeClient(unknown_refs={"-1001"}, dialogs_error=RuntimeError("dialogs failed"))

        with self.assertRaises(ValueError) as raised:
            await cache._resolve_channel_entity(client, "-1001", "acc:default")

        self.assertIn("Could not find the input entity", str(raised.exception))
        self.assertEqual(len(client.dialogs_calls), 2)
        self.assertEqual(len(client.entity_calls), 4)

    async def test_get_cached_message_recovers_from_a_cold_client(self):
        message = object()
        client = FakeClient(unknown_refs={"-1001"}, message=message)

        result = await cache._get_cached_message(client, "-1001", 42)

        self.assertIs(result, message)
        self.assertEqual(self._warmed_folders(client), [False, True])
        self.assertIn("acc:default:-1001:42", cache._MESSAGE_CACHE)

    async def test_cached_message_skips_telegram_on_the_second_call(self):
        message = object()
        client = FakeClient(message=message)

        await cache._get_cached_message(client, "-1001", 42)
        await cache._get_cached_message(client, "-1001", 42)

        self.assertEqual(len(client.entity_calls), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
