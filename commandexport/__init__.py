from .commandexport import CommandExport


async def setup(bot):
    await bot.add_cog(CommandExport(bot))
