from .cog import MinecraftCog

async def setup(bot):
    await bot.add_cog(MinecraftCog(bot))

async def can_unload(bot):
    cog = bot.get_cog("MinecraftCog")
    if cog and (cog.operation.locked() or cog.manager.lock.locked()
                or cog.manager.alive(cog.manager.mc) or cog.manager.alive(cog.manager.ph)):
        return "Сначала останови Minecraft/Porthole через /mc stop. Горячая выгрузка не прерывает игру."
    if cog:
        cog.accepting = False
    return None
