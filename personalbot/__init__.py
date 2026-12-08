from .personalbot import PersonalBot


async def setup(bot):
    await bot.add_cog(PersonalBot(bot))
