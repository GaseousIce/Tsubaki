from unittest.mock import AsyncMock, MagicMock, patch

import discord
import simcord
from discord import app_commands

from channel_clear import purge_channel


class TestPurgeChannel:
    async def test_purge_success_returns_count(self):
        channel = MagicMock(spec=discord.abc.Messageable)
        channel.purge = AsyncMock(return_value=["msg1", "msg2", "msg3"])
        channel.id = 123

        result = await purge_channel(channel)
        assert result == (3, None)
        channel.purge.assert_awaited_once_with(limit=100)

    async def test_purge_forbidden_returns_forbidden(self):
        channel = MagicMock(spec=discord.abc.Messageable)
        channel.purge = AsyncMock(side_effect=discord.Forbidden(MagicMock(), "no perms"))
        channel.id = 123

        result = await purge_channel(channel)
        assert result == (None, "forbidden")

    async def test_purge_http_exception_returns_api_error(self):
        channel = MagicMock(spec=discord.abc.Messageable)
        channel.purge = AsyncMock(side_effect=discord.HTTPException(MagicMock(), "rate limited"))
        channel.id = 123

        result = await purge_channel(channel)
        assert result[0] is None
        assert "API error" in result[1]

    async def test_purge_unsupported_channel_returns_error(self):
        non_purgeable = MagicMock(spec=[])  # lacks purge method
        non_purgeable.id = 999

        result = await purge_channel(non_purgeable)
        assert result == (None, "unsupported")

    async def test_purge_with_custom_limit(self):
        channel = MagicMock(spec=discord.abc.Messageable)
        channel.purge = AsyncMock(return_value=["msg1"])
        channel.id = 123

        result = await purge_channel(channel, limit=10)
        assert result == (1, None)
        channel.purge.assert_awaited_once_with(limit=10)


def _fake_loop():
    """Capture the coroutine and error handler of a tasks.loop without scheduling it."""
    captured = {"task": None, "error": None}

    def fake_loop(**kwargs):
        def decorator(func):
            mock_task = MagicMock()
            mock_task.coro = func
            mock_task.is_running.return_value = False
            mock_task.start = MagicMock()

            def error_dec(efunc):
                captured["error"] = efunc
                return efunc

            mock_task.error = error_dec
            captured["task"] = mock_task
            return mock_task

        return decorator

    return captured, fake_loop


class TestDailyClearScheduling:
    async def test_loop_starts_on_ready_only_once(self):
        import channel_clear

        captured, fake_loop = _fake_loop()
        listeners = {}

        def add_listener(func, name=None):
            listeners[name or getattr(func, "__name__", "listener")] = func

        bot = MagicMock()
        bot.add_listener = MagicMock(side_effect=add_listener)

        with patch.object(channel_clear.tasks, "loop", side_effect=fake_loop):
            channel_clear.setup(bot)

        assert captured["task"] is not None
        captured["task"].start.assert_not_called()

        captured["task"].is_running.return_value = False
        await listeners["on_ready"]()
        captured["task"].is_running.return_value = True
        await listeners["on_ready"]()

        captured["task"].start.assert_called_once()


class TestClearCommandCallback:
    def _setup(self):
        import channel_clear

        bot = MagicMock()
        registered_commands = {}

        def mock_command(**kwargs):
            def decorator(func):
                cmd = MagicMock()
                cmd.callback = func
                cmd.error = lambda f: f
                registered_commands[kwargs.get("name", func.__name__)] = cmd
                return cmd

            return decorator

        bot.tree.command = mock_command
        channel_clear.setup(bot)
        return registered_commands["clear"]

    def _interaction(self, channel=None):
        interaction = MagicMock(spec=discord.Interaction)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        interaction.user = "mod#0001"
        if channel is None:
            channel = MagicMock(spec=discord.TextChannel)
            channel.purge = AsyncMock()
        interaction.channel = channel
        return interaction

    async def test_clear_success(self):
        clear_cmd = self._setup()
        interaction = self._interaction()

        with patch("channel_clear.purge_channel", new_callable=AsyncMock, return_value=(5, None)) as mock_purge:
            await clear_cmd.callback(interaction)

        mock_purge.assert_awaited_once_with(interaction.channel, ctx_info="by mod#0001")
        interaction.followup.send.assert_awaited_once_with("✅ Successfully cleared **5** messages.", ephemeral=True)

    async def test_clear_permission_failure(self):
        clear_cmd = self._setup()
        interaction = self._interaction()

        with patch("channel_clear.purge_channel", new_callable=AsyncMock, return_value=(None, "forbidden")):
            await clear_cmd.callback(interaction)

        interaction.followup.send.assert_awaited_once_with(
            "❌ I don't have permission to delete messages here.", ephemeral=True
        )

    async def test_clear_api_error_feedback(self):
        clear_cmd = self._setup()
        interaction = self._interaction()

        with patch(
            "channel_clear.purge_channel", new_callable=AsyncMock, return_value=(None, "API error: Rate limited")
        ):
            await clear_cmd.callback(interaction)

        interaction.followup.send.assert_awaited_once_with(
            "❌ Failed to clear messages: API error: Rate limited", ephemeral=True
        )

    async def test_clear_unsupported_channel_feedback(self):
        clear_cmd = self._setup()
        interaction = self._interaction(channel=MagicMock(spec=[]))  # lacks purge

        await clear_cmd.callback(interaction)

        interaction.followup.send.assert_awaited_once_with(
            "❌ This channel does not support message purging.", ephemeral=True
        )


class TestClearErrorHandler:
    async def test_clear_error_missing_permissions(self):
        import channel_clear

        bot = MagicMock()
        registered_commands = {}

        def mock_command(**kwargs):
            def decorator(func):
                cmd = MagicMock()
                cmd.callback = func

                def error_dec(efunc):
                    cmd.on_error = efunc
                    return efunc

                cmd.error = error_dec
                registered_commands[kwargs.get("name", func.__name__)] = cmd
                return cmd

            return decorator

        bot.tree.command = mock_command
        channel_clear.setup(bot)
        clear_cmd = registered_commands["clear"]

        interaction = MagicMock(spec=discord.Interaction)
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()
        error = app_commands.MissingPermissions(["manage_messages"])

        await clear_cmd.on_error(interaction, error)
        interaction.response.send_message.assert_awaited_once_with(
            "❌ You need Manage Messages permission to use /clear.", ephemeral=True
        )

    async def test_clear_error_check_failure(self):
        import channel_clear

        bot = MagicMock()
        registered_commands = {}

        def mock_command(**kwargs):
            def decorator(func):
                cmd = MagicMock()
                cmd.callback = func

                def error_dec(efunc):
                    cmd.on_error = efunc
                    return efunc

                cmd.error = error_dec
                registered_commands[kwargs.get("name", func.__name__)] = cmd
                return cmd

            return decorator

        bot.tree.command = mock_command
        channel_clear.setup(bot)
        clear_cmd = registered_commands["clear"]

        interaction = MagicMock(spec=discord.Interaction)
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()
        error = app_commands.CheckFailure("Failed")

        await clear_cmd.on_error(interaction, error)
        interaction.response.send_message.assert_awaited_once_with(
            "❌ You do not have permission to run this command.", ephemeral=True
        )


class TestDailyClearLoopBody:
    async def test_purges_every_configured_channel(self):
        import channel_clear

        captured, fake_loop = _fake_loop()
        bot = MagicMock()

        with (
            patch.object(channel_clear.tasks, "loop", side_effect=fake_loop),
            patch("channel_clear.datetime") as mock_dt,
            patch(
                "channel_clear.db.get_auto_clear_targets",
                new_callable=AsyncMock,
                return_value=[(1, [11, 12], 3), (2, [21], 3)],
            ) as mock_targets,
            patch("channel_clear._clear_configured_channel", new_callable=AsyncMock) as mock_clear,
        ):
            mock_dt.now.return_value.hour = 3
            channel_clear.setup(bot)
            await captured["task"].coro()

        mock_targets.assert_awaited_once()
        assert [call.args for call in mock_clear.await_args_list] == [
            (bot, 1, 11),
            (bot, 1, 12),
            (bot, 2, 21),
        ]

    async def test_skips_guilds_scheduled_for_another_hour(self):
        import channel_clear

        captured, fake_loop = _fake_loop()
        bot = MagicMock()

        with (
            patch.object(channel_clear.tasks, "loop", side_effect=fake_loop),
            patch("channel_clear.datetime") as mock_dt,
            patch(
                "channel_clear.db.get_auto_clear_targets",
                new_callable=AsyncMock,
                return_value=[(1, [11], 3), (2, [21], 4)],
            ),
            patch("channel_clear._clear_configured_channel", new_callable=AsyncMock) as mock_clear,
        ):
            mock_dt.now.return_value.hour = 3
            channel_clear.setup(bot)
            await captured["task"].coro()

        assert [call.args for call in mock_clear.await_args_list] == [(bot, 1, 11)]

    async def test_db_failure_is_logged_and_skipped(self):
        import channel_clear

        captured, fake_loop = _fake_loop()
        bot = MagicMock()

        with (
            patch.object(channel_clear.tasks, "loop", side_effect=fake_loop),
            patch(
                "channel_clear.db.get_auto_clear_targets",
                new_callable=AsyncMock,
                side_effect=RuntimeError("db down"),
            ),
            patch("channel_clear._clear_configured_channel", new_callable=AsyncMock) as mock_clear,
            patch("channel_clear.logger.exception") as mock_log,
        ):
            channel_clear.setup(bot)
            await captured["task"].coro()

        mock_clear.assert_not_awaited()
        mock_log.assert_called_once()
        assert "Failed to load auto-clear targets" in mock_log.call_args[0][0]

    async def test_error_listener_logs(self):
        import channel_clear

        captured, fake_loop = _fake_loop()
        bot = MagicMock()

        with (
            patch.object(channel_clear.tasks, "loop", side_effect=fake_loop),
            patch("channel_clear.logger.exception") as mock_log,
        ):
            channel_clear.setup(bot)
            assert captured["error"] is not None
            await captured["error"](RuntimeError("Task loop crashed"))

        mock_log.assert_called_once()
        assert "Unhandled exception in daily_clear task loop" in mock_log.call_args[0][0]


class TestClearConfiguredChannel:
    async def test_cached_channel_is_purged(self):
        import channel_clear

        bot = MagicMock()
        channel = MagicMock(spec=discord.TextChannel)
        channel.purge = AsyncMock()
        bot.get_channel.return_value = channel

        with patch("channel_clear.purge_channel", new_callable=AsyncMock, return_value=(5, None)) as mock_purge:
            await channel_clear._clear_configured_channel(bot, 1, 123)

        bot.get_channel.assert_called_once_with(123)
        bot.fetch_channel.assert_not_called()
        mock_purge.assert_awaited_once_with(channel, "(daily, guild 1)", limit=100)

    async def test_uncached_channel_is_fetched(self):
        import channel_clear

        bot = MagicMock()
        channel = MagicMock(spec=discord.TextChannel)
        channel.purge = AsyncMock()
        bot.get_channel.return_value = None
        bot.fetch_channel = AsyncMock(return_value=channel)

        with patch("channel_clear.purge_channel", new_callable=AsyncMock, return_value=(2, None)) as mock_purge:
            await channel_clear._clear_configured_channel(bot, 2, 456)

        bot.fetch_channel.assert_awaited_once_with(456)
        mock_purge.assert_awaited_once_with(channel, "(daily, guild 2)", limit=100)

    async def test_missing_channel_logs_error(self):
        import channel_clear

        bot = MagicMock()
        bot.get_channel.return_value = None
        bot.fetch_channel = AsyncMock(return_value=None)

        with (
            patch("channel_clear.purge_channel", new_callable=AsyncMock) as mock_purge,
            patch("channel_clear.logger.error") as mock_log,
        ):
            await channel_clear._clear_configured_channel(bot, 1, 999)

        mock_purge.assert_not_awaited()
        assert any("not found" in str(arg) for call in mock_log.call_args_list for arg in call[0])

    async def test_unsupported_channel_logs_error(self):
        import channel_clear

        bot = MagicMock()
        bot.get_channel.return_value = MagicMock(spec=[])  # lacks purge method

        with (
            patch("channel_clear.purge_channel", new_callable=AsyncMock) as mock_purge,
            patch("channel_clear.logger.error") as mock_log,
        ):
            await channel_clear._clear_configured_channel(bot, 1, 999)

        mock_purge.assert_not_awaited()
        assert any("does not support purge" in str(arg) for call in mock_log.call_args_list for arg in call[0])

    async def test_purge_failure_is_logged(self):
        import channel_clear

        bot = MagicMock()
        bot.get_channel.return_value = MagicMock(spec=discord.TextChannel)

        with (
            patch("channel_clear.purge_channel", new_callable=AsyncMock, return_value=(None, "forbidden")),
            patch("channel_clear.logger.error") as mock_log,
        ):
            await channel_clear._clear_configured_channel(bot, 1, 999)

        assert any("Daily clear failed" in str(arg) for call in mock_log.call_args_list for arg in call[0])

    async def test_deleted_channel_is_swallowed(self):
        import channel_clear

        bot = MagicMock()
        bot.get_channel.return_value = None
        bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(), "gone"))

        with patch("channel_clear.logger.warning") as mock_log:
            await channel_clear._clear_configured_channel(bot, 1, 999)

        assert any("no longer exists" in str(arg) for call in mock_log.call_args_list for arg in call[0])

    async def test_unexpected_exception_is_swallowed(self):
        import channel_clear

        bot = MagicMock()
        bot.get_channel.side_effect = Exception("Discord API explosion")

        with patch("channel_clear.logger.exception") as mock_log:
            await channel_clear._clear_configured_channel(bot, 1, 999)

        mock_log.assert_called_once()
        assert "Failed to run daily channel clear" in mock_log.call_args[0][0]


class TestAutoClearCommand:
    def _setup(self):
        import channel_clear

        bot = MagicMock()
        registered = {}

        def mock_command(**kwargs):
            def decorator(func):
                cmd = MagicMock()
                cmd.callback = func

                def error_dec(efunc):
                    cmd.on_error = efunc
                    return efunc

                cmd.error = error_dec
                registered[kwargs.get("name", func.__name__)] = cmd
                return cmd

            return decorator

        bot.tree.command = mock_command
        channel_clear.setup(bot)
        return registered["autoclear"]

    async def test_dashboard_shows_configured_channels(self):
        autoclear_cmd = self._setup()

        interaction = MagicMock(spec=discord.Interaction)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        interaction.guild_id = 42
        interaction.guild = MagicMock()
        interaction.guild.name = "Test Guild"

        cfg = {"auto_clear_channels": [111, 222]}
        with patch("channel_clear.db.get_or_create_guild_config", new_callable=AsyncMock, return_value=cfg):
            await autoclear_cmd.callback(interaction)

        kwargs = interaction.followup.send.await_args.kwargs
        assert kwargs["ephemeral"] is True
        assert "<#111>, <#222>" in kwargs["embed"].fields[1].value
        assert "03:00 UTC (default)" in kwargs["embed"].fields[2].value
        assert kwargs["view"].channel_ids == [111, 222]
        assert kwargs["view"].hour_utc == 3

    async def test_dashboard_db_failure(self):
        autoclear_cmd = self._setup()

        interaction = MagicMock(spec=discord.Interaction)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        interaction.guild_id = 42

        with (
            patch(
                "channel_clear.db.get_or_create_guild_config",
                new_callable=AsyncMock,
                side_effect=RuntimeError("db down"),
            ),
            patch("channel_clear.logger.exception"),
        ):
            await autoclear_cmd.callback(interaction)

        interaction.followup.send.assert_awaited_once_with("❌ Failed to load auto-clear settings.", ephemeral=True)

    async def test_select_persists_channels(self):
        import channel_clear

        view = channel_clear.AutoClearDashboardView(999, [])
        first, second = MagicMock(), MagicMock()
        first.id, second.id = 11, 22
        view.channel_select._values = [first, second]

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild_id = 999
        interaction.user.guild_permissions.administrator = True
        interaction.response.edit_message = AsyncMock()
        interaction.guild = MagicMock()
        interaction.guild.name = "Test Guild"

        cfg = {"auto_clear_channels": [11, 22]}
        with patch("channel_clear.db.update_guild_config", new_callable=AsyncMock, return_value=cfg) as mock_update:
            await view.channel_callback(interaction)

        mock_update.assert_awaited_once_with(999, auto_clear_channels=[11, 22])
        assert view.channel_ids == [11, 22]
        interaction.response.edit_message.assert_awaited_once()

    async def test_select_persists_hour(self):
        import channel_clear

        view = channel_clear.AutoClearDashboardView(999, [], 3)
        view.hour_select._values = ["5"]

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild_id = 999
        interaction.user.guild_permissions.administrator = True
        interaction.response.edit_message = AsyncMock()
        interaction.guild = MagicMock()
        interaction.guild.name = "Test Guild"

        cfg = {"auto_clear_channels": [], "auto_clear_hour_utc": 5}
        with patch("channel_clear.db.update_guild_config", new_callable=AsyncMock, return_value=cfg) as mock_update:
            await view.hour_callback(interaction)

        mock_update.assert_awaited_once_with(999, auto_clear_hour_utc=5)
        assert view.hour_utc == 5
        interaction.response.edit_message.assert_awaited_once()

    async def test_reset_restores_default_hour(self):
        import channel_clear

        view = channel_clear.AutoClearDashboardView(999, [111], 7)

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild_id = 999
        interaction.user.guild_permissions.administrator = True
        interaction.response.edit_message = AsyncMock()
        interaction.guild = MagicMock()
        interaction.guild.name = "Test Guild"

        cfg = {"auto_clear_channels": [111], "auto_clear_hour_utc": 3}
        with patch("channel_clear.db.update_guild_config", new_callable=AsyncMock, return_value=cfg) as mock_update:
            await view.reset_callback(interaction)

        mock_update.assert_awaited_once_with(999, auto_clear_hour_utc=3)
        assert view.hour_utc == 3

    async def test_invalid_hour_selection(self):
        import channel_clear

        view = channel_clear.AutoClearDashboardView(999, [], 3)
        view.hour_select._values = []

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild_id = 999
        interaction.user.guild_permissions.administrator = True
        interaction.response.send_message = AsyncMock()

        await view.hour_callback(interaction)

        interaction.response.send_message.assert_awaited_once_with("❌ Invalid time selection.", ephemeral=True)

    async def test_select_save_failure(self):
        import channel_clear

        view = channel_clear.AutoClearDashboardView(999, [])
        view.channel_select._values = []

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild_id = 999
        interaction.user.guild_permissions.administrator = True
        interaction.response.send_message = AsyncMock()

        with (
            patch(
                "channel_clear.db.update_guild_config",
                new_callable=AsyncMock,
                side_effect=RuntimeError("db down"),
            ),
            patch("channel_clear.logger.exception"),
        ):
            await view.channel_callback(interaction)

        interaction.response.send_message.assert_awaited_once_with(
            "❌ Failed to save auto-clear settings.", ephemeral=True
        )

    async def test_view_rejects_non_admin(self):
        import channel_clear

        view = channel_clear.AutoClearDashboardView(999, [])

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild_id = 999
        interaction.user.guild_permissions.administrator = False
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()

        assert await view.interaction_check(interaction) is False
        interaction.response.send_message.assert_awaited_once()

    async def test_view_rejects_other_guild(self):
        import channel_clear

        view = channel_clear.AutoClearDashboardView(999, [])

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild_id = 123
        interaction.user.guild_permissions.administrator = True
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()

        assert await view.interaction_check(interaction) is False
        interaction.response.send_message.assert_awaited_once_with(
            "❌ This component does not belong to this server.", ephemeral=True
        )

    async def test_error_handler_missing_permissions(self):
        autoclear_cmd = self._setup()

        interaction = MagicMock(spec=discord.Interaction)
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()

        await autoclear_cmd.on_error(interaction, app_commands.MissingPermissions(["administrator"]))

        interaction.response.send_message.assert_awaited_once_with(
            "❌ You need Administrator permission to use /autoclear.", ephemeral=True
        )


class TestClearSimCordIntegration:
    async def test_simcord_clear_with_permission(self, simcord_env):
        guild = simcord_env.create_guild()
        channel = guild.create_text_channel("general")
        mod_role = guild.create_role("Mod", permissions=discord.Permissions(manage_messages=True))
        mod = guild.add_member(simcord_env.create_user("mod"), roles=[mod_role])
        user = guild.add_member(simcord_env.create_user("user"))

        for i in range(5):
            await user.send(channel, f"Message {i}")

        assert len(channel.history()) == 5

        result = await mod.slash(channel, "clear")
        assert result.followups
        assert "Successfully cleared **5** messages" in result.followups[0].content
        assert len(channel.history()) == 0

    async def test_simcord_clear_unprivileged_rejected(self, simcord_env):
        guild = simcord_env.create_guild()
        channel = guild.create_text_channel("general")
        user = guild.add_member(simcord_env.create_user("user"))

        await user.send(channel, "Cannot delete me")

        result = await user.slash(channel, "clear")
        assert result.response is not None
        assert "Manage Messages permission" in result.response.content
        assert len(channel.history()) == 1
        simcord.asserts.assert_error(simcord_env, app_commands.errors.MissingPermissions)
