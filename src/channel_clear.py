import logging
from datetime import datetime, time, timezone

import discord
from discord import app_commands
from discord.ext import tasks

import db

logger = logging.getLogger("discord")


async def purge_channel(
    channel: discord.abc.Messageable,
    ctx_info: str = "",
    limit: int | None = 100,
) -> tuple[int | None, str | None]:
    """Purge messages in channel.

    Returns:
        tuple[int | None, str | None]: (count, None) on success,
        (None, "unsupported") if channel does not support purge,
        (None, "forbidden") if bot lacks permissions,
        (None, f"API error: {e}") on HTTPException.
    """
    if not hasattr(channel, "purge"):
        logger.error("Channel %s does not support purge", getattr(channel, "id", None))
        return (None, "unsupported")

    try:
        deleted = await channel.purge(limit=limit)
        count = len(deleted)
        logger.info("Cleared %d messages in channel %s %s", count, getattr(channel, "id", ""), ctx_info)
        return (count, None)
    except discord.Forbidden:
        logger.error("Missing permissions to clear channel %s", getattr(channel, "id", ""))
        return (None, "forbidden")
    except discord.HTTPException as e:
        logger.error("Failed to clear channel %s: %s", getattr(channel, "id", ""), e)
        return (None, f"API error: {e}")


async def _clear_configured_channel(bot, guild_id: int, channel_id: int) -> None:
    """Purge a single channel selected for the daily auto-clear."""
    try:
        channel = bot.get_channel(channel_id)
        if channel is None:
            channel = await bot.fetch_channel(channel_id)
        if channel is None:
            logger.error("Daily clear channel %s (guild %s) not found", channel_id, guild_id)
            return
        if not hasattr(channel, "purge"):
            logger.error("Daily clear channel %s (guild %s) does not support purge", channel_id, guild_id)
            return
        _count, err = await purge_channel(channel, f"(daily, guild {guild_id})", limit=100)
        if err:
            logger.error("Daily clear failed in channel %s (guild %s): %s", channel_id, guild_id, err)
    except discord.NotFound:
        logger.warning("Daily clear channel %s (guild %s) no longer exists", channel_id, guild_id)
    except Exception as exc:
        logger.exception("Failed to run daily channel clear in channel %s (guild %s): %s", channel_id, guild_id, exc)


def _build_autoclear_embed(guild: discord.Guild, channel_ids: list[int], hour_utc: int) -> discord.Embed:
    channels = ", ".join(f"<#{cid}>" for cid in channel_ids) or "none"
    schedule = f"Every day at {hour_utc:02d}:00 UTC"
    if hour_utc == db.DEFAULT_AUTO_CLEAR_HOUR_UTC:
        schedule += " (default)"
    embed = discord.Embed(title=f"🧹 Auto-Clear Settings — {guild.name}", color=discord.Color.blurple())
    embed.add_field(name="Status", value="🟢 Enabled" if channel_ids else "🔴 Disabled", inline=True)
    embed.add_field(name="Channels", value=channels, inline=True)
    embed.add_field(name="Schedule", value=schedule, inline=True)
    embed.set_footer(text="Clears up to 100 messages per channel. Leave the time at its default unless needed.")
    return embed


class AutoClearDashboardView(discord.ui.View):
    def __init__(self, guild_id: int, channel_ids: list[int], hour_utc: int = db.DEFAULT_AUTO_CLEAR_HOUR_UTC):
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.channel_ids = channel_ids
        self.hour_utc = hour_utc

        defaults = [discord.Object(id=cid) for cid in channel_ids[:10]]
        self.channel_select = discord.ui.ChannelSelect(
            placeholder="Select channels to auto-clear...",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=10,
            default_values=defaults,
            custom_id="autoclear_channels",
            row=0,
        )
        self.channel_select.callback = self.channel_callback
        self.add_item(self.channel_select)

        default_hour = db.DEFAULT_AUTO_CLEAR_HOUR_UTC
        self.hour_select = discord.ui.Select(
            placeholder="Select the daily purge time (UTC)...",
            options=[
                discord.SelectOption(
                    label=f"{hour:02d}:00 UTC",
                    value=str(hour),
                    description="Default" if hour == default_hour else None,
                    default=(hour == hour_utc),
                )
                for hour in range(24)
            ],
            custom_id="autoclear_hour",
            row=1,
        )
        self.hour_select.callback = self.hour_callback
        self.add_item(self.hour_select)

        self.reset_btn = discord.ui.Button(
            label=f"Reset time to default ({default_hour:02d}:00 UTC)",
            style=discord.ButtonStyle.secondary,
            custom_id="autoclear_reset_hour",
            row=2,
        )
        self.reset_btn.callback = self.reset_callback
        self.add_item(self.reset_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id and interaction.guild_id != self.guild_id:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ This component does not belong to this server.", ephemeral=True
                )
            return False
        perms = getattr(interaction.user, "guild_permissions", None)
        if not perms or not perms.administrator:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ Only server administrators can modify auto-clear settings.", ephemeral=True
                )
            return False
        return True

    async def channel_callback(self, interaction: discord.Interaction):
        selected = [channel.id for channel in self.channel_select.values]
        await self._save(interaction, auto_clear_channels=selected)

    async def hour_callback(self, interaction: discord.Interaction):
        try:
            hour = int(self.hour_select.values[0])
        except (IndexError, TypeError, ValueError):
            await interaction.response.send_message("❌ Invalid time selection.", ephemeral=True)
            return
        await self._save(interaction, auto_clear_hour_utc=hour)

    async def reset_callback(self, interaction: discord.Interaction):
        await self._save(interaction, auto_clear_hour_utc=db.DEFAULT_AUTO_CLEAR_HOUR_UTC)

    async def _save(self, interaction: discord.Interaction, **updates) -> None:
        try:
            cfg = await db.update_guild_config(self.guild_id, **updates)
        except Exception as exc:
            logger.exception("Failed to save auto-clear settings: %s", exc)
            await interaction.response.send_message("❌ Failed to save auto-clear settings.", ephemeral=True)
            return
        self.channel_ids = cfg.get("auto_clear_channels", self.channel_ids)
        self.hour_utc = cfg.get("auto_clear_hour_utc", self.hour_utc)
        embed = _build_autoclear_embed(interaction.guild, self.channel_ids, self.hour_utc)
        await interaction.response.edit_message(embed=embed, view=self)


def setup(bot):
    @bot.tree.command(name="clear", description="Clear the latest 100 messages in this channel")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.checks.has_permissions(manage_messages=True)
    async def clear(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        count, err = await purge_channel(interaction.channel, ctx_info=f"by {interaction.user}")

        if count is not None:
            await interaction.followup.send(f"✅ Successfully cleared **{count}** messages.", ephemeral=True)
        elif err == "forbidden":
            await interaction.followup.send("❌ I don't have permission to delete messages here.", ephemeral=True)
        elif err == "unsupported":
            await interaction.followup.send("❌ This channel does not support message purging.", ephemeral=True)
        else:
            await interaction.followup.send(f"❌ Failed to clear messages: {err}", ephemeral=True)

    @clear.error
    async def clear_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        target = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        try:
            if isinstance(error, app_commands.MissingPermissions):
                await target("❌ You need Manage Messages permission to use /clear.", ephemeral=True)
            elif isinstance(error, app_commands.CheckFailure):
                await target("❌ You do not have permission to run this command.", ephemeral=True)
            else:
                logger.error("Unhandled error in /clear: %s", error)
                await target("An error occurred.", ephemeral=True)
        except discord.HTTPException:
            pass

    @bot.tree.command(name="autoclear", description="Configure daily auto-clear channels and purge time")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def autoclear(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            cfg = await db.get_or_create_guild_config(interaction.guild_id)
        except Exception as exc:
            logger.exception("Failed to load auto-clear config: %s", exc)
            await interaction.followup.send("❌ Failed to load auto-clear settings.", ephemeral=True)
            return

        channel_ids = cfg.get("auto_clear_channels", [])
        hour_utc = cfg.get("auto_clear_hour_utc", db.DEFAULT_AUTO_CLEAR_HOUR_UTC)
        embed = _build_autoclear_embed(interaction.guild, channel_ids, hour_utc)
        view = AutoClearDashboardView(interaction.guild_id, channel_ids, hour_utc)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @autoclear.error
    async def autoclear_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        target = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        try:
            if isinstance(error, app_commands.MissingPermissions):
                await target("❌ You need Administrator permission to use /autoclear.", ephemeral=True)
            elif isinstance(error, app_commands.CheckFailure):
                await target("❌ You do not have permission to run this command.", ephemeral=True)
            else:
                logger.error("Unhandled error in /autoclear: %s", error)
                await target("An error occurred.", ephemeral=True)
        except discord.HTTPException:
            pass

    @tasks.loop(time=[time(hour=hour, tzinfo=timezone.utc) for hour in range(24)])
    async def daily_clear():
        current_hour = datetime.now(timezone.utc).hour
        try:
            targets = await db.get_auto_clear_targets()
        except Exception as exc:
            logger.exception("Failed to load auto-clear targets: %s", exc)
            return
        for guild_id, channel_ids, hour_utc in targets:
            if hour_utc != current_hour:
                continue
            for channel_id in channel_ids:
                await _clear_configured_channel(bot, guild_id, channel_id)

    @daily_clear.error
    async def daily_clear_error(error: Exception):
        logger.exception("Unhandled exception in daily_clear task loop: %s", error)

    async def on_ready():
        if not daily_clear.is_running():
            daily_clear.start()

    bot.add_listener(on_ready)
