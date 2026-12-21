def is_admin(interaction, guild_id):
    return interaction.guild_id == guild_id and interaction.permissions.administrator

def can_view_activity(interaction, bot):
    if interaction.guild_id != bot.guild_id:
        return False
    if interaction.permissions.administrator:
        return True
    allowed = set(bot.config.get("activity", {}).get("allowed_role_ids", []))
    return any(role.id in allowed for role in getattr(interaction.user, "roles", ()))
