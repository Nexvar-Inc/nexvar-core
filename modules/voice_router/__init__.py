from .cog import VoiceRouterCog


async def setup(bot):
    await bot.add_cog(VoiceRouterCog(bot))
