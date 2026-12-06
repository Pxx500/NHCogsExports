import asyncio
import os
import unittest
from importlib.util import find_spec
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

import discord
from discord.ext import commands


class ExportLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_export_commands_require_manage_messages_in_a_server(self):
        from exports.cog import Exports

        for command in Exports.__cog_commands__:
            with self.subTest(command=command.name):
                self.assertEqual(command.requires.user_perms, discord.Permissions(manage_messages=True))
                self.assertIsNone(command.requires.privilege_level)
                with self.assertRaises(commands.NoPrivateMessage):
                    for check in command.checks:
                        await discord.utils.maybe_coroutine(check, SimpleNamespace(guild=None))

    async def test_unloading_removes_commands_and_waits_for_active_dump_cleanup(self):
        from tests.test_research_dump import LogChannel
        from tests.test_research_dump_commands import context

        self.assertIsNotNone(find_spec("exports"))
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        async with bot:
            await bot.load_extension("exports")
            self.assertEqual(
                sorted(command.name for command in bot.commands if command.cog_name == "Exports"),
                ["channeldump", "channeldumpcancel", "userdump"],
            )
            ctx, channel, _ = context()
            entered = asyncio.Event()

            async def history(**kwargs):
                entered.set()
                await asyncio.Event().wait()
                yield

            channel.history = history
            bot._connection.user = mock.Mock(id=123)
            with (
                TemporaryDirectory() as directory,
                mock.patch("exports.cog.cog_data_path", return_value=directory),
                mock.patch.object(discord, "TextChannel", LogChannel),
            ):
                command = bot.get_command("channeldump")
                run = asyncio.create_task(command(ctx, arguments="20"))
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    await bot.unload_extension("exports")
                    self.assertTrue(run.done())
                    self.assertFalse(any("file" in call.kwargs for call in ctx.send.await_args_list))
                    self.assertIn("cancelled", ctx.send.return_value.edit.await_args.kwargs["content"])
                    self.assertEqual(os.listdir(directory), [])
                finally:
                    if not run.done():
                        run.cancel()
                    await asyncio.gather(run, return_exceptions=True)
            for name in ("channeldump", "channeldumpcancel", "userdump"):
                self.assertIsNone(bot.get_command(name))
            await bot.load_extension("exports")
            self.assertIsNotNone(bot.get_command("channeldump"))
