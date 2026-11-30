# CommandExport

Author: LadyLeigh

Bot owner only: `.commandexport`, `.commandexport all`, `.commandexport cog Economy`. The JSON (or compressed ZIP for large exports) is sent only by DM. Commands are inspected, never executed. Includes loaded prefix commands and nested subcommands, local application command tree (global and connected guild scopes), argument metadata, aliases, help, Red privilege and permission evidence, plus best-effort Tags, CustomCommands and TwitchBridge custom command metadata. No saved tag responses or credentials are intentionally collected. Custom checks, permission overrides, built-in listener commands (including TwitchBridge), unloaded cogs, and remote slash synchronization are not resolved; permissions marked declared_only or review_required are not verified effective access. See errors and limitations in the export.
