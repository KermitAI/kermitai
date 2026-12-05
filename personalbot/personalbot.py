import asyncio
import logging
import os

import discord
from discord import app_commands
from redbot.core import commands

log = logging.getLogger("red.kermitai.personalbot")


class PersonalClient(discord.Client):
    def __init__(self, guild_id, primary_bot_id):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.guild_id = guild_id
        self.primary_bot_id = primary_bot_id
        self.tree = app_commands.CommandTree(self)
        self.tree.add_command(
            app_commands.Command(
                name="personalbot-ping",
                description="Check your custom bot connection.",
                callback=self.ping,
            ),
            guild=discord.Object(id=guild_id),
        )

    async def setup_hook(self):
        if self.user.id == self.primary_bot_id:
            raise ValueError("The Paimon application cannot be a custom bot.")
        # Upsert only our command. A tree sync would replace other guild commands.
        command = self.tree.get_command(
            "personalbot-ping", guild=discord.Object(id=self.guild_id)
        )
        await self.http.upsert_guild_command(
            self.application_id, self.guild_id, command.to_dict(self.tree)
        )

    async def ping(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            "Connected to Paimon.", ephemeral=True
        )

    async def on_message(self, message):
        if (
            message.guild is not None
            and message.guild.id == self.guild_id
            and not message.author.bot
            and message.content.strip() == "!personalbot-ping"
        ):
            await message.reply("Connected to Paimon.", mention_author=False)


class PersonalBot(commands.Cog):
    """Manage custom Discord identities inside the current Red process."""

    def __init__(self, bot):
        self.bot = bot
        self.clients = {}
        self._startup = None

    async def cog_load(self):
        self._startup = asyncio.create_task(self._start_after_red())

    async def cog_unload(self):
        self._startup.cancel()
        await asyncio.gather(self._startup, return_exceptions=True)
        await asyncio.gather(
            *(self._stop(guild_id) for guild_id in tuple(self.clients))
        )

    async def _start_after_red(self):
        await self.bot.wait_until_ready()
        for key in sorted(os.environ):
            guild = key.removeprefix("PAIMON_PERSONALBOT_TOKEN_")
            if not key.startswith("PAIMON_PERSONALBOT_TOKEN_") or not (
                guild.isascii() and guild.isdecimal() and 0 < int(guild) < 2**64
            ):
                continue
            token = os.environ[key].strip()
            if not token:
                continue
            guild_id = int(guild)
            if guild_id in self.clients:
                continue
            client = PersonalClient(guild_id, self.bot.user.id)
            task = asyncio.create_task(self._run(client, token))
            self.clients[guild_id] = (client, task)

    async def _run(self, client, token):
        try:
            await client.login(token)
            await client.connect()
        except Exception as exc:
            log.error(
                "Custom bot for guild %s stopped (%s).",
                client.guild_id,
                type(exc).__name__,
            )
        finally:
            await client.close()

    async def _stop(self, guild_id):
        client, task = self.clients.pop(guild_id)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await client.close()

    def client_for_guild(self, guild_id):
        """Return the connected client for a guild, when available."""
        entry = self.clients.get(guild_id)
        if entry is None:
            return None
        client, task = entry
        if not task.done() and client.is_ready() and client.get_guild(guild_id):
            return client
        return None

    @commands.command(name="personalbotstatus")
    @commands.is_owner()
    @commands.guild_only()
    async def personalbot_status(self, ctx):
        """Check this server's custom bot connection."""
        guild_id = ctx.guild.id
        client = self.client_for_guild(guild_id)
        if client:
            status = f"Connected as application `{client.application_id}`."
        elif guild_id in self.clients:
            status = "Configured. The custom bot is currently unavailable."
        else:
            status = "No custom bot is configured for this server."
        await ctx.send(status)
