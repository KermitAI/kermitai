import asyncio
import logging
import os
from copy import copy

import discord
from discord import app_commands
from discord.ext.commands import ArgumentParsingError
from cryptography.fernet import Fernet
from redbot.core import Config, commands
from redbot.core.data_manager import cog_data_path

log = logging.getLogger("red.kermitai.personalbot")

# Review each command's Discord calls before enabling it on a custom client.
BRIDGED_PREFIX_COMMANDS = {
    "birthday": "Birthday",
    "birthday setup": "Birthday",
    "birthday schedule": "Birthday",
    "birthday settings": "Birthday",
    "birthday test": "Birthday",
    "birthday forget": "Birthday",
    "birthday disable": "Birthday",
    "marry": "Marriage",
    "marry propose": "Marriage",
    "marry proposals": "Marriage",
    "marry accept": "Marriage",
    "marry decline": "Marriage",
    "marry cancel": "Marriage",
    "marry profile": "Marriage",
    "marry style": "Marriage",
    "marry edit": "Marriage",
    "marry keepsake": "Marriage",
    "marry visibility": "Marriage",
    "marry divorce": "Marriage",
    "gift": "Marriage",
    "gift shop": "Marriage",
    "gift buy": "Marriage",
    "gift send": "Marriage",
    "gift inventory": "Marriage",
    "gift settings": "Marriage",
    "marriageset": "Marriage",
    "marriageset channel": "Marriage",
    "crate": "Crates",
    "crate inventory": "Crates",
    "crate leaderboard": "Crates",
    "crate give": "Crates",
    "crate remove": "Crates",
    "crate resetcooldown": "Crates",
    "crate pull": "Crates",
    "crateset": "Crates",
    "crateset show": "Crates",
    "quote": "Quotes",
    "quoteset": "Quotes",
    "quoteset channel": "Quotes",
    "quoteset anyone": "Quotes",
    "quoteset addrole": "Quotes",
    "quoteset removerole": "Quotes",
    "quoteset listroles": "Quotes",
    "quoteset settings": "Quotes",
    "twitchset": "TwitchBridge",
    "twitchset status": "TwitchBridge",
    "twitchcommand": "TwitchBridge",
    "twitchcommand list": "TwitchBridge",
    "twitchcommand add": "TwitchBridge",
    "twitchcommand edit": "TwitchBridge",
    "twitchcommand preview": "TwitchBridge",
    "twitchcommand destination": "TwitchBridge",
    "twitchcommand mode": "TwitchBridge",
    "twitchcommand platform": "TwitchBridge",
    "twitchcommand permission": "TwitchBridge",
    "twitchcommand cooldown": "TwitchBridge",
    "twitchcommand remove": "TwitchBridge",
    "twitchcommand alias": "TwitchBridge",
    "twitchcommand alias add": "TwitchBridge",
    "twitchcommand alias list": "TwitchBridge",
    "twitchcommand alias remove": "TwitchBridge",
}


class PersonalClient(discord.Client):
    def __init__(self, guild_id, dispatch_prefix):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.guild_id = guild_id
        self.dispatch_prefix = dispatch_prefix
        self.active = False
        self.tree = app_commands.CommandTree(self)
        self.tree.add_command(
            app_commands.Command(
                name="personalbot-ping",
                description="Check your custom bot connection.",
                callback=self.ping,
            ),
            guild=discord.Object(id=guild_id),
        )

    async def register_probe(self):
        # Upsert only our command. A tree sync would replace other guild commands.
        command = self.tree.get_command(
            "personalbot-ping", guild=discord.Object(id=self.guild_id)
        )
        await self.http.upsert_guild_command(
            self.application_id, self.guild_id, command.to_dict(self.tree)
        )

    async def ping(self, interaction: discord.Interaction):
        message = "Connected to Paimon." if self.active else "Connection unavailable."
        await interaction.response.send_message(message, ephemeral=True)

    async def on_message(self, message):
        if (
            not self.active
            or message.guild is None
            or message.guild.id != self.guild_id
            or message.author.bot
        ):
            return
        if message.content.strip() == "!personalbot-ping":
            await message.reply("Connected to Paimon.", mention_author=False)
            return
        mention, separator, invocation = message.content.partition(" ")
        if separator and mention in (self.user.mention, f"<@!{self.user.id}>"):
            await self.dispatch_prefix(message, invocation)
            return
        await self.dispatch_prefix(message)


class LinkError(Exception):
    """A setup failure safe to show to the bot owner."""


class TokenForm(discord.ui.Modal, title="Connect a custom Discord bot"):
    token = discord.ui.TextInput(label="Custom bot token", max_length=200)

    def __init__(self, cog, guild_id, rotate):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.rotate = rotate

    async def on_submit(self, interaction):
        if not await self.cog.authorize(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.cog.save_link(self.guild_id, self.token.value.strip(), self.rotate)
        except LinkError as exc:
            message = str(exc)
        except Exception as exc:
            log.error("Custom bot setup failed for guild %s (%s).", self.guild_id, type(exc).__name__)
            message = "Setup failed. Check Paimon's logs for the error type."
        else:
            message = f"Custom bot connected for guild `{self.guild_id}`."
        await interaction.followup.send(message, ephemeral=True)


class PersonalBot(commands.Cog):
    """Manage custom Discord identities inside the current Red process."""

    personalbot = app_commands.Group(
        name="personalbot", description="Manage Paimon's custom Discord identities."
    )

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=381097224566903417)
        self.config.register_global(links={})
        self.key_path = cog_data_path(self) / "personalbot.key"
        self.clients = {}
        self.lock = asyncio.Lock()
        self.closing = False

    async def cog_load(self):
        self.bot.add_check(self.allow_primary_prefix, call_once=True)
        self.startup = asyncio.create_task(self.restore_links())

    async def cog_unload(self):
        self.closing = True
        self.bot.remove_check(self.allow_primary_prefix, call_once=True)
        self.startup.cancel()
        await asyncio.gather(self.startup, return_exceptions=True)
        async with self.lock:
            clients = tuple(self.clients.values())
            self.clients.clear()
            await asyncio.gather(*(self.stop(entry) for entry in clients))

    def cipher(self, *, create=False):
        if create and not self.key_path.exists():
            with os.fdopen(
                os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                "wb",
            ) as key_file:
                key_file.write(Fernet.generate_key())
        return Fernet(self.key_path.read_bytes())

    async def restore_links(self):
        await self.bot.wait_until_ready()
        async with self.lock:
            for guild_id, record in (await self.config.links()).items():
                try:
                    token = self.cipher().decrypt(record["token"].encode()).decode()
                    entry = await self.connect(int(guild_id), token, record["application_id"])
                except Exception as exc:
                    log.error("Custom bot restore failed for guild %s (%s).", guild_id, type(exc).__name__)
                else:
                    self.activate(int(guild_id), entry)

    async def connect(self, guild_id, token, expected_application=None):
        client = PersonalClient(guild_id, self.dispatch_prefix)
        gateway = ready = None
        connected = False
        try:
            await asyncio.wait_for(client.login(token), timeout=15)
            if client.user.id == self.bot.user.id:
                raise LinkError("Use a separate Discord application for the custom bot.")
            if expected_application is not None and client.application_id != expected_application:
                raise LinkError("Use a refreshed token from the same application.")
            gateway = asyncio.create_task(client.connect())
            ready = asyncio.create_task(client.wait_until_ready())
            finished, _ = await asyncio.wait(
                (gateway, ready), timeout=75, return_when=asyncio.FIRST_COMPLETED
            )
            if gateway in finished:
                await gateway
                raise LinkError("The custom bot disconnected during setup.")
            if ready not in finished:
                if client.ws is None:
                    raise LinkError(
                        "Token accepted, but Paimon could not open the custom bot's "
                        "Discord Gateway connection within 75 seconds. Check the "
                        "discord.client connection logs on the VPS."
                    )
                raise LinkError(
                    "The Discord Gateway opened, but the custom bot did not "
                    "become ready within 75 seconds."
                )
            await ready
            guild = client.get_guild(guild_id)
            if guild is None or guild.unavailable:
                raise LinkError("Invite the custom bot to the selected server first.")
            await asyncio.wait_for(client.register_probe(), timeout=15)
            connected = True
            return client, gateway
        except discord.LoginFailure:
            raise LinkError("Discord rejected the custom bot token.") from None
        except discord.PrivilegedIntentsRequired:
            raise LinkError("Enable Message Content Intent on the custom Discord application.") from None
        except discord.ConnectionClosed as exc:
            raise LinkError(f"Discord closed the custom bot connection (code {exc.code}).") from None
        except discord.Forbidden:
            raise LinkError(
                "Discord denied command registration. Reauthorize the custom bot "
                "in the selected server with the applications.commands scope."
            ) from None
        except asyncio.TimeoutError:
            raise LinkError("Discord took too long to respond. Try again.") from None
        finally:
            if ready is not None and not ready.done():
                ready.cancel()
                await asyncio.gather(ready, return_exceptions=True)
            if not connected:
                await self.stop((client, gateway))

    @staticmethod
    async def stop(entry):
        client, gateway = entry
        client.active = False
        if gateway is not None:
            gateway.cancel()
            await asyncio.gather(gateway, return_exceptions=True)
        await client.close()

    def activate(self, guild_id, entry):
        client, gateway = entry
        self.clients[guild_id] = entry
        client.active = True
        gateway.add_done_callback(lambda task: self.gateway_finished(guild_id, task))

    @staticmethod
    def gateway_finished(guild_id, task):
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error("Custom bot gateway stopped for guild %s (%s).", guild_id, type(error).__name__)

    def client_for_guild(self, guild_id):
        entry = self.clients.get(guild_id)
        if entry is not None:
            client, gateway = entry
            guild = client.get_guild(guild_id)
            if client.active and not gateway.done() and client.is_ready() and guild and not guild.unavailable:
                return client
        return None

    def is_bridged_prefix(self, ctx):
        if ctx.prefix is None or ctx.command is None:
            return False
        command = ctx.command
        words = ctx.message.content[len(ctx.prefix):].split()
        for word in words[1:]:
            if not isinstance(command, commands.Group):
                break
            subcommand = command.all_commands.get(word)
            if subcommand is None:
                return (
                    command.qualified_name == "crate"
                    and command.cog is not None
                    and command.cog is self.bot.get_cog("Crates")
                    and self.is_named_crate_pull(ctx)
                )
            command = subcommand
        cog_name = BRIDGED_PREFIX_COMMANDS.get(command.qualified_name)
        cog = self.bot.get_cog(cog_name) if cog_name else None
        return cog is not None and command.cog is cog

    @staticmethod
    def is_named_crate_pull(ctx):
        # Match the argument parsing used by the crate group's fallback callback.
        view = copy(ctx.view)
        try:
            view.skip_ws()
            crate_name = view.get_quoted_word()
            view.skip_ws()
            action = view.get_quoted_word()
        except ArgumentParsingError:
            return False
        return bool(crate_name and action and action.lower() == "pull")

    def allow_primary_prefix(self, ctx):
        if (
            ctx.guild is None
            or getattr(ctx, "personalbot_routed", False)
            or not self.is_bridged_prefix(ctx)
            or ctx.prefix.startswith("<@")
        ):
            return True
        return self.client_for_guild(ctx.guild.id) is None

    async def dispatch_prefix(self, message, invocation=None):
        if invocation is not None:
            prefixes = await self.bot.get_valid_prefixes(message.guild)
            if not prefixes:
                return
            # Keep the Discord message state and the original argument text.
            message = copy(message)
            message.content = prefixes[0] + invocation.lstrip()
        ctx = await self.bot.get_context(message)
        if not self.is_bridged_prefix(ctx):
            return
        if invocation is None and ctx.prefix.startswith("<@"):
            return
        ctx.personalbot_routed = True
        await self.bot.invoke(ctx)

    async def guild_for_delivery(self, guild):
        """Resolve the Discord identity that should send messages for this guild."""
        if str(guild.id) not in await self.config.links():
            return guild
        client = self.client_for_guild(guild.id)
        return client.get_guild(guild.id) if client is not None else None

    async def save_link(self, guild_id, token, rotate):
        async with self.lock:
            if self.closing:
                raise LinkError("PersonalBot is reloading. Open the command again.")
            links = await self.config.links()
            key = str(guild_id)
            record = links.get(key)
            if rotate and record is None:
                raise LinkError("This guild has no link. Use /personalbot add first.")
            if not rotate and record is not None:
                raise LinkError("This guild already has a link. Use /personalbot rotate.")
            if not token:
                raise LinkError("Enter a custom bot token.")
            cipher = self.cipher(create=not links)
            expected = record["application_id"] if record else None
            entry = await self.connect(guild_id, token, expected)
            application_id = entry[0].application_id
            try:
                if any(
                    other_key != key and other["application_id"] == application_id
                    for other_key, other in links.items()
                ):
                    raise LinkError("This Discord application is already linked to another guild.")
                links[key] = {
                    "application_id": application_id,
                    "token": cipher.encrypt(token.encode()).decode(),
                }
                await self.config.links.set(links)
            except BaseException:
                await self.stop(entry)
                raise
            previous = self.clients.get(guild_id)
            if previous is not None:
                previous[0].active = False
            self.activate(guild_id, entry)
            if previous is not None:
                await self.stop(previous)

    async def authorize(self, interaction):
        if not self.closing and await self.bot.is_owner(interaction.user):
            return True
        await interaction.response.send_message(
            "This command is available to Paimon's bot owner.", ephemeral=True
        )
        return False

    async def target_guild(self, interaction, value):
        if not await self.authorize(interaction):
            return None
        if value.isascii() and value.isdecimal() and len(value) <= 20:
            guild_id = int(value)
            if 0 < guild_id < 2**64:
                return guild_id
        await interaction.response.send_message(
            "Enter a valid Discord server ID.", ephemeral=True
        )
        return None

    @personalbot.command(name="add", description="Link a custom bot to a Discord server.")
    async def add(self, interaction: discord.Interaction, guild_id: str):
        target = await self.target_guild(interaction, guild_id)
        if target is not None:
            await interaction.response.send_modal(TokenForm(self, target, rotate=False))

    @personalbot.command(name="rotate", description="Replace a linked custom bot's token.")
    async def rotate(self, interaction: discord.Interaction, guild_id: str):
        target = await self.target_guild(interaction, guild_id)
        if target is not None:
            await interaction.response.send_modal(TokenForm(self, target, rotate=True))

    @personalbot.command(name="status", description="Check a server's custom bot connection.")
    async def status(self, interaction: discord.Interaction, guild_id: str):
        target = await self.target_guild(interaction, guild_id)
        if target is not None:
            await interaction.response.send_message(
                await self.link_status(target), ephemeral=True
            )

    async def link_status(self, guild_id):
        record = (await self.config.links()).get(str(guild_id))
        if record is None:
            return "No custom bot is configured for this server."
        state = "Connected" if self.client_for_guild(guild_id) else "Unavailable"
        return f"{state}. Guild `{guild_id}`, application `{record['application_id']}`."

    @personalbot.command(name="remove", description="Remove a server's custom bot link.")
    async def remove(self, interaction: discord.Interaction, guild_id: str):
        target = await self.target_guild(interaction, guild_id)
        if target is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            links = await self.config.links()
            if links.pop(str(target), None) is None:
                message = "No custom bot is configured for this server."
            else:
                await self.config.links.set(links)
                entry = self.clients.pop(target, None)
                if entry is not None:
                    await self.stop(entry)
                message = f"Removed the custom bot link for guild `{target}`."
        await interaction.followup.send(message, ephemeral=True)

    @commands.command(name="personalbotstatus")
    @commands.is_owner()
    @commands.guild_only()
    async def personalbot_status(self, ctx):
        """Check this server's custom bot connection."""
        await ctx.send(await self.link_status(ctx.guild.id))
