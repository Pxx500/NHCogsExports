from __future__ import annotations

import asyncio
import io
import logging
import typing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import discord
from redbot.core import commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

from . import research_dump
from .members import ExportTooLarge, build_csv_export, resolve_guild_members

log = logging.getLogger("red.NHCogsExports")
CHANNEL_DUMP_PROGRESS_INTERVAL_SECONDS = 30.0


async def _finish_task(task: asyncio.Future):
    """Wait for cleanup even when its caller is cancelled."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


def _channel_is_private(guild: typing.Any, channel: typing.Any) -> bool:
    default_role = getattr(guild, "default_role", None)
    permissions_for = getattr(channel, "permissions_for", None)
    if default_role is None or not callable(permissions_for):
        return False
    try:
        permissions = permissions_for(default_role)
    except (AttributeError, TypeError):
        return False
    return not bool(getattr(permissions, "view_channel", True))


def _require_private_member_destination(ctx: commands.Context) -> None:
    channel = ctx.channel
    thread = isinstance(channel, discord.Thread)
    feedback = "Member export requires a private channel where I can attach files"
    if not (thread and channel.is_private()) and not _channel_is_private(ctx.guild, channel):
        log.info("Member export refused in public channel %s for guild %s", channel.id, ctx.guild.id)
        raise commands.UserFeedbackCheckFailure(feedback)

    permissions = channel.permissions_for(ctx.guild.me) if ctx.guild.me is not None else None
    required = ("view_channel", "send_messages_in_threads" if thread else "send_messages", "attach_files")
    missing = tuple(name for name in required if not getattr(permissions, name, False))
    if missing:
        log.warning("Member export refused in channel %s for guild %s; missing bot permissions: %s",
                    channel.id, ctx.guild.id, ", ".join(missing))
        raise commands.UserFeedbackCheckFailure(feedback)


@dataclass
class _ChannelDumpRun:
    task: asyncio.Task
    progress: research_dump.DumpProgress
    cancellation_requested: bool = False

    def cancel(self) -> bool:
        if self.cancellation_requested or self.task.done():
            return False
        self.cancellation_requested = True
        self.task.cancel()
        return True


class Exports(commands.Cog):
    """Export server members and Discord channel history privately."""

    def __init__(self, bot: Red):
        self.bot = bot
        self._unloading = False
        self._channel_dump_jobs: dict[int, _ChannelDumpRun] = {}
        self._member_exports: set[asyncio.Task] = set()

    async def cog_unload(self) -> None:
        self._unloading = True
        member_exports = tuple(self._member_exports)
        dumps = tuple(self._channel_dump_jobs.values())
        for task in member_exports:
            task.cancel()
        for dump in dumps:
            dump.cancel()

        await _finish_task(asyncio.gather(
            *member_exports, *(dump.task for dump in dumps), return_exceptions=True
        ))

    async def red_delete_data_for_user(self, *, requester, user_id: int) -> None:
        """The cog has no persistent user records."""

    @commands.command(name="userdump", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.cooldown(1, 30, commands.BucketType.guild)
    async def userdump(self, ctx: commands.Context) -> None:
        """Export current server members, names and join dates as CSV"""
        if self._unloading:
            return
        task = asyncio.current_task()
        self._member_exports.add(task)
        try:
            await self._export_members(ctx)
        finally:
            self._member_exports.remove(task)

    async def _export_members(self, ctx: commands.Context) -> None:
        _require_private_member_destination(ctx)
        if not (
            self.bot.intents.members and (
                self.bot.application_flags.gateway_guild_members
                or self.bot.application_flags.gateway_guild_members_limited
            )
        ):
            raise commands.UserFeedbackCheckFailure(
                "Member export requires the Server Members intent"
            )

        guild = ctx.guild
        members, member_issue = await resolve_guild_members(guild)
        if members is None:
            raise commands.UserFeedbackCheckFailure(
                f"Discord's member list is incomplete ({member_issue}), try again later"
            )

        rows = (
            (
                member.id, member.name, member.display_name, member.nick or "",
                member.created_at.isoformat(),
                member.joined_at.isoformat() if member.joined_at else "",
            )
            for member in members
        )
        try:
            export = await _finish_task(asyncio.create_task(asyncio.to_thread(
                build_csv_export,
                ("user_id", "handle", "display_name", "server_nickname", "account_created_at", "joined_at"),
                rows, guild.filesize_limit, "userdump",
            )))
        except ExportTooLarge:
            await ctx.send("Member export is too large to upload")
            return

        _require_private_member_destination(ctx)
        file = discord.File(io.BytesIO(export.data), filename=export.filename)
        try:
            await ctx.send(file=file, allowed_mentions=discord.AllowedMentions.none())
        finally:
            file.close()

    def _get_text_channel_or_thread(
        self, guild: discord.Guild, channel_id: int | None
    ) -> discord.TextChannel | discord.Thread | None:
        if channel_id is None:
            return None
        channel = guild.get_channel(channel_id)
        if channel is None and hasattr(guild, "get_thread"):
            channel = guild.get_thread(channel_id)
        if channel is None:
            channel = self.bot.get_channel(channel_id)
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel
        return None

    async def _fetch_text_channel_or_thread(
        self, guild: discord.Guild, channel_id: int | None
    ) -> discord.TextChannel | discord.Thread | None:
        channel = self._get_text_channel_or_thread(guild, channel_id)
        if channel is not None or channel_id is None:
            return channel
        fetch_channel = getattr(guild, "fetch_channel", None)
        if not callable(fetch_channel):
            return None
        try:
            channel = await fetch_channel(channel_id)
        except discord.NotFound:
            return None
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel
        return None

    def _channel_dump_status(self, progress, started: float, status: str = "running") -> str:
        elapsed = int(asyncio.get_running_loop().time() - started)
        hours, remainder = divmod(elapsed, 3600)
        minutes, seconds = divmod(remainder, 60)
        phases = {
            "starting": "Preparing channel dump",
            "reading": f"Reading #{progress.channel_name}",
            "attachments": f"Downloading attachments from #{progress.channel_name}",
            "packaging": "Packing ZIP files",
            "uploading": "Uploading ZIP files",
        }
        current = progress.latest_message_at.strftime("%Y-%m-%d %H:%M UTC") if progress.latest_message_at else "starting"
        text = (
            f"**Channel dump: {status}**\n"
            f"Stage: {phases[progress.phase]}\n"
            f"Source channels: {len(progress.counts)}\n"
            f"Messages exported: {sum(progress.counts.values()):,}\n"
            f"Current log date: {current}\n"
            f"Elapsed: {hours:02}:{minutes:02}:{seconds:02}"
        )
        if progress.retry_until is not None:
            remaining = max(0, int(progress.retry_until - asyncio.get_running_loop().time()))
            text += f"\nWaiting for Discord, retry in {remaining}s"
        if progress.attachments_downloaded or progress.attachments_failed or progress.phase == "attachments":
            text += (f"\nAttachments: {progress.attachments_downloaded} downloaded, "
                     f"{progress.attachments_failed} failed, {progress.attachment_bytes / (1024 ** 2):.1f} MiB received")
        if status == "incomplete":
            text += "\nSome history or attachments couldn't be read. See the error metadata in the ZIP"
        return text

    async def _channel_dump_update_status(self, ctx, message, progress, started, status="running") -> bool:
        if not _channel_is_private(ctx.guild, ctx.channel):
            return False
        try:
            await message.edit(
                content=self._channel_dump_status(progress, started, status),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as error:
            log.warning("Channel dump status update failed in guild %s", ctx.guild.id, exc_info=error)
            return False
        return True

    async def _channel_dump_heartbeat(self, ctx, message, progress, started) -> None:
        while True:
            await asyncio.sleep(CHANNEL_DUMP_PROGRESS_INTERVAL_SECONDS)
            if not await self._channel_dump_update_status(ctx, message, progress, started):
                return

    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.command(name="channeldump", usage="<channel_id> [channel_ids...] [--limit N] [--after DATE|ID] [--before DATE|ID] [--order newest|oldest] [--author ID] [--has attachments|images|videos|embeds|links] [--attachments]", ignore_extra=False)
    async def channeldump(
        self,
        ctx: commands.Context,
        *, arguments: str = "",
    ) -> None:
        """Dump text channels or individual forum posts by ID, with progress updates"""
        mentions = discord.AllowedMentions.none()
        if not _channel_is_private(ctx.guild, ctx.channel):
            await ctx.send(
                "Run this export in a private moderator channel",
                allowed_mentions=mentions,
            )
            return
        if not arguments.strip():
            await ctx.send_help(ctx.command)
            return
        try:
            channel_ids, options = research_dump.parse_arguments(arguments)
        except ValueError as error:
            await ctx.send(str(error), allowed_mentions=mentions)
            return
        channels = []
        for channel_id in channel_ids:
            try:
                channel = await self._fetch_text_channel_or_thread(ctx.guild, channel_id)
            except discord.InvalidData:
                channel = None
            except discord.Forbidden:
                await ctx.send(
                    "I don't have access to {channel_id}".format(channel_id=channel_id),
                    allowed_mentions=mentions,
                )
                return
            except discord.HTTPException:
                await ctx.send(
                    "Discord couldn't fetch {channel_id}, try again later".format(channel_id=channel_id),
                    allowed_mentions=mentions,
                )
                return
            if channel is None or channel.guild.id != ctx.guild.id or not (
                isinstance(channel, discord.TextChannel)
                or isinstance(channel.parent, discord.ForumChannel)
            ):
                await ctx.send(
                    "{channel_id} isn't a text channel or forum post in this server".format(channel_id=channel_id),
                    allowed_mentions=mentions,
                )
                return
            permissions = channel.permissions_for(ctx.guild.me)
            if not permissions.view_channel or not permissions.read_message_history:
                await ctx.send(
                    "I need View Channel and Read Message History in every source channel",
                    allowed_mentions=mentions,
                )
                return
            channels.append(channel)
        if not ctx.channel.permissions_for(ctx.guild.me).attach_files:
            await ctx.send(
                "I need Attach Files in this channel", allowed_mentions=mentions
            )
            return
        if ctx.guild.id in self._channel_dump_jobs:
            await ctx.send(
                "A channel dump is already running for this server",
                allowed_mentions=mentions,
            )
            return

        await self._run_channel_dump(ctx, channels, options)

    async def _run_channel_dump(self, ctx, channels, options) -> None:
        if self._unloading or not _channel_is_private(ctx.guild, ctx.channel):
            return
        mentions = discord.AllowedMentions.none()
        run = _ChannelDumpRun(
            asyncio.current_task(),
            research_dump.DumpProgress(counts=dict.fromkeys((channel.id for channel in channels), 0)),
        )
        self._channel_dump_jobs[ctx.guild.id] = run
        cutoff = datetime.now(timezone.utc)
        started = asyncio.get_running_loop().time()
        temporary = None
        heartbeat = None
        status_message = None
        status = "failed"
        try:
            status_message = await ctx.send(
                self._channel_dump_status(run.progress, started),
                allowed_mentions=mentions,
            )
            heartbeat = asyncio.create_task(self._channel_dump_heartbeat(ctx, status_message, run.progress, started))
            temporary = TemporaryDirectory(prefix="channel-dump-", dir=cog_data_path(self))
            result = await research_dump.dump_channels(
                channels,
                Path(temporary.name),
                bot_id=self.bot.user.id,
                upload_limit=ctx.guild.filesize_limit,
                cutoff=cutoff,
                progress=run.progress,
                options=options,
            )
            for archive in result.archives:
                if self._unloading:
                    status = "cancelled"
                    return
                if not _channel_is_private(ctx.guild, ctx.channel):
                    await ctx.send(
                        "This channel is no longer private. The remaining dump wasn't sent",
                        allowed_mentions=mentions,
                    )
                    return
                file = discord.File(archive, filename=archive.name)
                try:
                    await ctx.send(file=file, allowed_mentions=mentions)
                finally:
                    file.close()
            status = "complete" if result.complete else "incomplete"
            for channel_id, error in result.failures:
                log.warning("Channel dump could not read source %s in guild %s", channel_id, ctx.guild.id, exc_info=error)
        except asyncio.CancelledError:
            status = "cancelled"
        finally:
            try:
                await _finish_task(asyncio.create_task(self._finalize_channel_dump(
                    ctx, heartbeat, temporary, status_message, run.progress, started, status
                )))
            finally:
                self._channel_dump_jobs.pop(ctx.guild.id, None)

    async def _finalize_channel_dump(
        self,
        ctx,
        heartbeat: asyncio.Task[typing.Any] | None,
        temporary: TemporaryDirectory | None,
        status_message,
        progress,
        started: float,
        status: str,
    ) -> None:
        if heartbeat is not None:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
        try:
            if temporary is not None:
                await asyncio.to_thread(temporary.cleanup)
        finally:
            if status_message is not None:
                await self._channel_dump_update_status(ctx, status_message, progress, started, status)

    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.command(name="channeldumpcancel", ignore_extra=False)
    async def channeldumpcancel(self, ctx: commands.Context) -> None:
        """Cancel the active channel dump on this server"""
        mentions = discord.AllowedMentions.none()
        if not _channel_is_private(ctx.guild, ctx.channel):
            await ctx.send("Run this command in a private moderator channel", allowed_mentions=mentions)
            return
        run = self._channel_dump_jobs.get(ctx.guild.id)
        if run is None:
            await ctx.send("No channel dump is running for this server", allowed_mentions=mentions)
        elif run.cancel():
            await ctx.send("Cancellation requested. Waiting for file cleanup", allowed_mentions=mentions)
        else:
            await ctx.send("Cancellation is already in progress", allowed_mentions=mentions)
