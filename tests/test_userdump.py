import asyncio
import threading
import types
import unittest
from datetime import datetime, timezone
from unittest import mock

import discord
from redbot.core.commands import UserFeedbackCheckFailure

from exports import cog as exports
from exports import members


class FakeChannel:
    def __init__(self, guild, public):
        self.id = 321
        self.guild = guild
        self.public = public
        self.bot_permissions = types.SimpleNamespace(view_channel=True, send_messages=True, attach_files=True)

    def permissions_for(self, target):
        if target is self.guild.default_role:
            return types.SimpleNamespace(view_channel=self.public)
        if target is self.guild.me:
            return self.bot_permissions
        raise AssertionError("Unexpected permissions target")


class FakeGuild:
    def __init__(self, *, public=False):
        self.id = 123
        self.default_role = object()
        self.me = object()
        self.filesize_limit = 10_000_000
        self.chunked = True
        self.members = []
        self.channel = FakeChannel(self, public)


def make_context(guild):
    return types.SimpleNamespace(guild=guild, channel=guild.channel, send=mock.AsyncMock())


class MemberExportTests(unittest.IsolatedAsyncioTestCase):
    def make_cog(self):
        return exports.Exports(types.SimpleNamespace(
            intents=discord.Intents(members=True),
            application_flags=discord.ApplicationFlags(gateway_guild_members=True),
        ))

    async def test_userdump_fetches_current_members_and_exports_distinct_names_and_dates(self):
        guild = FakeGuild()
        guild.unavailable = False
        guild.chunked = False
        guild.member_count = 2
        created = datetime(2025, 5, 19, tzinfo=timezone.utc)
        joined = datetime(2026, 11, 20, tzinfo=timezone.utc)

        async def chunk(*, cache):
            self.assertTrue(cache)
            guild.chunked = True
            guild.members = [
                types.SimpleNamespace(id=10, name="account", display_name="Nick", nick="Nick",
                                      created_at=created, joined_at=joined, bot=False),
                types.SimpleNamespace(id=11, name="app", display_name="Global", nick=None,
                                      created_at=created, joined_at=None, bot=True),
            ]

        guild.chunk = chunk
        ctx = make_context(guild)
        worker_ids = []
        build = exports.build_csv_export

        def capture_build(*args):
            worker_ids.append(threading.get_ident())
            return build(*args)

        with mock.patch.object(exports, "build_csv_export", capture_build):
            await exports.Exports.userdump.callback(self.make_cog(), ctx)
        self.assertEqual(len(worker_ids), 1)
        self.assertNotEqual(worker_ids[0], threading.get_ident())
        sent = ctx.send.await_args.kwargs["file"]
        self.assertEqual(sent.filename, "userdump.csv")
        self.assertEqual(sent.fp.getvalue().decode().splitlines(), [
            "user_id,handle,display_name,server_nickname,account_created_at,joined_at",
            "10,account,Nick,Nick,2025-05-19T00:00:00+00:00,2026-11-20T00:00:00+00:00",
            "11,app,Global,,2025-05-19T00:00:00+00:00,",
        ])

    async def test_userdump_refuses_public_destination_or_incomplete_roster(self):
        for public in (True, False):
            with self.subTest(public=public):
                guild = FakeGuild(public=public)
                guild.unavailable = False
                guild.chunked = False
                guild.member_count = 10
                guild.chunk = mock.AsyncMock(return_value=[])
                ctx = make_context(guild)
                with self.assertRaises(UserFeedbackCheckFailure):
                    await exports.Exports.userdump.callback(self.make_cog(), ctx)
                self.assertEqual(guild.chunk.await_count, 0 if public else 1)
                ctx.send.assert_not_awaited()

    async def test_userdump_times_out_without_sending_a_partial_file(self):
        guild = FakeGuild()
        guild.chunked, guild.unavailable = False, False

        async def never_finishes(*, cache):
            await asyncio.Event().wait()

        guild.chunk = never_finishes
        ctx = make_context(guild)
        with mock.patch.object(members, "MEMBER_EXPORT_TIMEOUT_SECONDS", 0.01):
            with self.assertRaisesRegex(UserFeedbackCheckFailure, "timed out"):
                await asyncio.wait_for(exports.Exports.userdump.callback(self.make_cog(), ctx), 1)
        ctx.send.assert_not_awaited()

    async def test_userdump_checks_thread_visibility_and_thread_send_permission(self):
        for private, parent_public, can_send, allowed in (
            (True, True, True, True), (False, True, True, False),
            (False, False, True, True), (True, False, False, False),
        ):
            with self.subTest(private=private, parent_public=parent_public, can_send=can_send):
                guild = FakeGuild(public=parent_public)
                guild.member_count, guild.unavailable = 0, False
                ctx = make_context(guild)
                guild.channel.bot_permissions.send_messages = not can_send
                guild.channel.bot_permissions.send_messages_in_threads = can_send
                ctx.channel = mock.Mock(spec=discord.Thread)
                ctx.channel.is_private = mock.Mock(return_value=private)
                ctx.channel.permissions_for = guild.channel.permissions_for
                if allowed:
                    await exports.Exports.userdump.callback(self.make_cog(), ctx)
                    ctx.send.assert_awaited_once()
                else:
                    with self.assertRaises(UserFeedbackCheckFailure):
                        await exports.Exports.userdump.callback(self.make_cog(), ctx)
                    ctx.send.assert_not_awaited()

    async def test_userdump_accepts_completed_chunk_despite_member_count_drift(self):
        guild = FakeGuild()
        guild.unavailable = False
        guild.chunked = False
        guild.member_count = 11
        created = datetime(2025, 5, 19, tzinfo=timezone.utc)
        joined = datetime(2026, 11, 20, tzinfo=timezone.utc)
        fresh = [
            types.SimpleNamespace(
                id=idx,
                name=f"user{idx}",
                display_name=f"User {idx}",
                nick=None,
                created_at=created,
                joined_at=joined,
                bot=False,
            )
            for idx in range(1, 11)
        ]

        async def chunk(*, cache):
            self.assertTrue(cache)
            return fresh

        guild.chunk = chunk
        ctx = make_context(guild)

        await exports.Exports.userdump.callback(self.make_cog(), ctx)

        sent = ctx.send.await_args.kwargs["file"]
        lines = sent.fp.getvalue().decode().splitlines()
        self.assertEqual(len(lines), 11)
