"""Read-only command metadata inventory for Red."""
import inspect
import io
import json
import zipfile
from datetime import datetime, timezone

import discord
from redbot.core import commands

LEVELS = {"NONE": "everyone", "MOD": "moderator", "ADMIN": "administrator",
          "GUILD_OWNER": "guild_owner", "BOT_OWNER": "bot_owner"}
GROUPS = ["everyone", "moderator", "administrator", "guild_owner", "bot_owner"]


def label(obj):
    if obj is None or obj is inspect.Parameter.empty:
        return None
    return getattr(obj, "__qualname__", getattr(obj, "name", str(obj)))


def permissions(value):
    if value is None:
        return []
    try:
        return [name for name, enabled in value if enabled]
    except (TypeError, ValueError):
        return []


def default_value(value):
    if value is inspect.Parameter.empty:
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return {"type": type(value).__name__, "dynamic_or_complex": True}


def check_names(checks):
    return [getattr(check, "__qualname__", type(check).__name__) for check in checks or []]


def chain(command):
    result = []
    while command is not None:
        result.append(command)
        command = getattr(command, "parent", None)
    return list(reversed(result))


def requirement(obj):
    req = getattr(obj, "requires", None)
    privilege = getattr(getattr(req, "privilege_level", None), "name", None)
    user = permissions(getattr(req, "user_perms", None))
    bot = permissions(getattr(req, "bot_perms", None))
    return {
        "name": getattr(obj, "qualified_name", getattr(obj, "name", None)),
        "declared_privilege": privilege,
        "declared_level": LEVELS.get(privilege),
        "user_permissions": user,
        "bot_permissions": bot,
        "checks": check_names(getattr(obj, "checks", [])),
        "guild_only_check": any("guild_only" in n for n in check_names(getattr(obj, "checks", []))),
        "dm_only_check": any("dm_only" in n for n in check_names(getattr(obj, "checks", []))),
        "nsfw_check": any("nsfw" in n for n in check_names(getattr(obj, "checks", []))),
        "red_overridable_checks": check_names(getattr(req, "checks", [])),
    }


def prefix_permission(command):
    nodes = chain(command)
    cog = getattr(command, "cog", None)
    evidence = ([requirement(cog)] if cog is not None else []) + [requirement(n) for n in nodes]
    levels = [x["declared_level"] for x in evidence if x["declared_level"] in GROUPS]
    # Recognize the exact decorators in our TwitchBridge permission module.
    for n in nodes:
        for check in getattr(n, "checks", []):
            if getattr(check, "__module__", "").endswith("twitchbridge.permissions"):
                name = getattr(check, "__qualname__", "")
                if name == "staff_only.<locals>.predicate":
                    levels.append("moderator")
                elif name == "admin_only.<locals>.predicate":
                    levels.append("administrator")
    minimum = max(levels, key=GROUPS.index) if levels else None
    custom = any(x["checks"] or x["red_overridable_checks"] or x["user_permissions"] for x in evidence)
    # Red privilege and Discord permission checks can be alternatives, not always AND.
    # Runtime restrictions, rules and checks cannot safely be inferred from decorators alone.
    return {
        "minimum_declared_level": minimum,
        "allowed_groups_by_declared_level": GROUPS[GROUPS.index(minimum):] if minimum else None,
        "classification": "review_required" if custom or minimum is None else "declared_only",
        "effective_access_verified": False,
        "evidence": evidence,
        "note": "Red permission overrides, custom/cog/global checks and runtime conditions may alter access."
    }


def prefix_record(command):
    params = []
    for name, p in command.clean_params.items():
        required = getattr(p, "required", p.default is inspect.Parameter.empty)
        params.append({
            "name": name, "kind": getattr(p.kind, "name", str(p.kind)), "required": required,
            "annotation": label(p.annotation), "converter": label(getattr(p, "converter", None)),
            "default": default_value(p.default),
            "description": getattr(p, "description", None),
        })
    return {
        "platform": "discord_prefix",
        "command": command.qualified_name,
        "cog": command.cog_name or "Core / uncategorized",
        "aliases": list(command.aliases),
        "parent_aliases": [{"command": n.qualified_name, "aliases": list(n.aliases)}
                           for n in chain(command)[:-1]],
        "syntax": (command.qualified_name + " " + command.signature).strip(),
        "description": command.help or command.short_doc or None,
        "brief": command.short_doc or None,
        "arguments": params,
        "hidden":    command.hidden,
        "enabled": command.enabled,
        "group": hasattr(command, "commands"),
        "has_hybrid_application_command": getattr(command, "app_command", None) is not None,
        "permissions": prefix_permission(command),
    }


def slash_record(command, scope):
    params = []
    for p in getattr(command, "parameters", []):
        params.append({
            "name": p.name, "description": p.description, "required": p.required,
            "type": label(p.type), "default": default_value(p.default),
            "choices": [{"name": c.name, "value": default_value(c.value)}
                        for c in (p.choices or [])],
            "minimum": getattr(p, "min_value", None), "maximum": getattr(p, "max_value", None),
            "autocomplete": bool(getattr(p, "autocomplete", False)),
            "channel_types": [label(t) for t in getattr(p, "channel_types", []) or []],
        })
    evidence = []
    for n in chain(command):
        evidence.append({
            "name": getattr(n, "qualified_name", n.name),
            "default_member_permissions": permissions(getattr(n, "default_permissions", None)),
            "checks": check_names(getattr(n, "checks", [])),
            "guild_only": getattr(n, "guild_only", None),
            "nsfw": getattr(n, "nsfw", None),
        })
    binding = getattr(command, "binding", None)
    return {
        "platform": "discord_application", "scope": scope,
        "command": getattr(command, "qualified_name", command.name),
        "cog": getattr(binding, "qualified_name", type(binding).__name__ if binding else None),
        "type": label(getattr(command, "type", None)) or type(command).__name__,
        "description": getattr(command, "description", None),
        "arguments": params,
        "syntax": "/" + getattr(command, "qualified_name", command.name) + "".join(
            " <" + p["name"] + ">" if p["required"] else " [" + p["name"] + "]" for p in params),
        "permissions": {"classification": "review_required", "effective_access_verified": False,
                        "evidence": evidence,
                        "note": "Default Discord application permissions may be overridden; checks are not executed."}
    }


class CommandExport(commands.Cog):
    """Privately export the bot's registered command definitions."""

    def __init__(self, bot):
        self.bot = bot

    @commands.group(name="commandexport", invoke_without_command=True)
    @commands.is_owner()
    async def commandexport(self, ctx):
        """DM a complete JSON command inventory."""
        await self.export(ctx)

    @commandexport.command(name="all")
    @commands.is_owner()
    async def export_all(self, ctx):
        """Export all registered commands."""
        await self.export(ctx)

    @commandexport.command(name="cog")
    @commands.is_owner()
    async def export_cog(self, ctx, *, name: str):
        """Export only a named cog."""
        await self.export(ctx, name)

    async def export(self, ctx, selected=None):
        # Explicit gate also protects direct calls. Never execute inspected commands/checks.
        if not await self.bot.is_owner(ctx.author):
            return
        records, errors = [], []
        for c in sorted(set(self.bot.walk_commands()), key=lambda x: x.qualified_name):
            try:
                records.append(prefix_record(c))
            except Exception as exc:
                errors.append({"command": c.qualified_name, "error_type": type(exc).__name__})
        tree = self.bot.tree
        scopes = [(None, "global")] + [(g, str(g.id)) for g in self.bot.guilds]
        for guild, scope in scopes:
            try:
                for c in [*tree.walk_commands(guild=guild),
                          *tree.walk_commands(guild=guild, type=discord.AppCommandType.user),
                          *tree.walk_commands(guild=guild, type=discord.AppCommandType.message)]:
                    try:
                        records.append(slash_record(c, scope))
                    except Exception as exc:
                        errors.append({"command": c.name, "scope": scope, "error_type": type(exc).__name__})
            except Exception as exc:
                errors.append({"scope": scope, "error_type": type(exc).__name__})
        # Read only names/aliases, never tag scripts or saved responses.
        tags = self.bot.get_cog("Tags")
        if tags and callable(getattr(tags, "get_unique_tags", None)):
            for guild, scope in scopes:
                try:
                    for tag in tags.get_unique_tags(guild):
                        records.append({"platform": "discord_dynamic", "scope": scope,
                                        "cog": "Tags", "command": tag.name,
                                        "aliases": list(tag.aliases),
                                        "description": None, "arguments": None,
                                        "permissions": {"classification": "review_required"}})
                except Exception as exc:
                    errors.append({"source": "Tags", "scope": scope, "error_type": type(exc).__name__})
        custom = self.bot.get_cog("CustomCommands")
        if custom and callable(getattr(custom, "get_command_names", None)):
            for guild, scope in scopes[1:]:
                try:
                    for name in await custom.get_command_names(guild):
                        records.append({"platform": "discord_dynamic", "scope": scope,
                                        "cog": "CustomCommands", "command": name,
                                        "description": None, "arguments": None,
                                        "permissions": {"classification": "review_required"}})
                except Exception as exc:
                    errors.append({"source": "CustomCommands", "scope": scope, "error_type": type(exc).__name__})
        bridge = self.bot.get_cog("TwitchBridge")
        if bridge:
            # Read specific command maps only, not OAuth or account data.
            for guild, scope in scopes:
                try:
                    config = bridge.config if guild is None else bridge.config.guild(guild)
                    definitions = await (config.global_commands() if guild is None else config.custom_commands())
                    for name, entry in definitions.items():
                        if not isinstance(entry, dict):
                            continue
                        records.append({"platform": "twitch_dynamic", "scope": scope,
                                        "cog": "TwitchBridge", "command": name,
                                        "configured_platform": entry.get("platform"),
                                        "aliases": entry.get("aliases", []),
                                        "description": None, "arguments": None,
                                        "permissions": {"classification": "configured_only",
                                                        "configured_level": entry.get("permission")}})
                except Exception as exc:
                    errors.append({"source": "TwitchBridge", "scope": scope,
                                   "error_type": type(exc).__name__})
        if selected:
            records = [r for r in records if (r.get("cog") or "").casefold() == selected.casefold()]
            if not records:
                await ctx.send("No registered commands matched that cog.")
                return
        payload = {
            "schema_version": 1, "exported_at": datetime.now(timezone.utc).isoformat(),
            "loaded_cogs": sorted(self.bot.cogs), "selected_cog": selected,
            "count": len(records), "commands": records, "errors": errors,
            "limitations": [
                "Only loaded and locally registered commands are inventoried.",
                "Application tree entries are local definitions; remote sync status is not verified.",
                "Listener-driven commands require adapters; TwitchBridge custom command names are included, but its built-in Twitch chat commands are not automatically discovered.",
                "Descriptions are declared docs, not verified behavior; absent documentation is null.",
                "Permissions are declarative evidence, not effective authorization tests.",
                "Tag and custom command responses are intentionally excluded."
            ],
        }
        data = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        filename = "commands.json"
        if len(data) > 7 * 1024 * 1024:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(filename, data)
            data, filename = buf.getvalue(), "commands.zip"
        try:
            await ctx.author.send(f"Command inventory: {len(records)} entries; {len(errors)} collection errors.",
                                  file=discord.File(io.BytesIO(data), filename=filename))
        except discord.HTTPException:
            await ctx.send("Could not deliver the private export. Enable DMs and try again.")
            return
        if ctx.guild:
            await ctx.send("Command inventory sent privately.")
