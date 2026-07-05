import discord
from discord.ext import commands
from discord import app_commands
import os
import asyncio
import datetime
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv()

# ── MongoDB ────────────────────────────────────────────────────────────────────
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
mongo = MongoClient(MONGO_URI)
db = mongo["discord_bot"]
infractions_col = db["infractions"]
config_col = db["config"]
autoresponders_col = db["autoresponders"]
autopurge_col = db["autopurge"]
invites_col = db["invites"]         # tracks per-user invite stats
dm_announces_col = db["dm_announces"]   # stores dmannounce records for dmdelete
# TTL index — MongoDB auto-deletes documents 3 days after expire_at
dm_announces_col.create_index("expire_at", expireAfterSeconds=0)
invite_cache = {}                   # guild_id -> {invite_code: uses}

# ── Bot setup ──────────────────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True
intents.invites = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

# ══════════════════════════════════════════════════════════════════════════════
#  HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def get_config(guild_id: int) -> dict:
    return config_col.find_one({"guild_id": guild_id}) or {}

def set_config(guild_id: int, key: str, value):
    config_col.update_one({"guild_id": guild_id}, {"$set": {key: value}}, upsert=True)

async def send_log(guild: discord.Guild, embed: discord.Embed):
    cfg = get_config(guild.id)
    ch_id = cfg.get("log_channel")
    if ch_id:
        ch = guild.get_channel(int(ch_id))
        if ch:
            try:
                await ch.send(embed=embed)
            except Exception:
                pass

def mod_embed(color, title, **fields) -> discord.Embed:
    e = discord.Embed(title=title, color=color,
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    for k, v in fields.items():
        e.add_field(name=k.replace("_", " ").title(), value=str(v), inline=True)
    return e

def add_infraction(guild_id, user_id, mod_id, action, reason):
    infractions_col.insert_one({
        "guild_id": guild_id, "user_id": user_id, "mod_id": mod_id,
        "action": action, "reason": reason or "No reason provided",
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
    })

def count_warnings(guild_id, user_id) -> int:
    return infractions_col.count_documents({"guild_id": guild_id, "user_id": user_id, "action": "warn"})

def is_mod_check(member: discord.Member, guild_id: int) -> bool:
    if member.guild_permissions.administrator:
        return True
    cfg = get_config(guild_id)
    mod_role_id = cfg.get("mod_role")
    if mod_role_id:
        role = member.guild.get_role(int(mod_role_id))
        if role and role in member.roles:
            return True
    return False

def check_hierarchy(guild: discord.Guild, member: discord.Member) -> str | None:
    if member == guild.owner:
        return "❌ I cannot action the server owner."
    if member == guild.me:
        return "❌ I cannot action myself."
    if member.top_role >= guild.me.top_role:
        return (
            "❌ **Role Hierarchy Error**\n"
            "My role is not high enough to action this user.\n"
            "Go to **Server Settings → Roles** and drag my role above theirs."
        )
    return None

# ── Unified respond helper (works for both ctx and interaction) ────────────────
async def respond(ctx_or_inter, content=None, embed=None, ephemeral=False):
    if isinstance(ctx_or_inter, discord.Interaction):
        if ctx_or_inter.response.is_done():
            await ctx_or_inter.followup.send(content=content, embed=embed, ephemeral=ephemeral)
        else:
            await ctx_or_inter.response.send_message(content=content, embed=embed, ephemeral=ephemeral)
    else:
        await ctx_or_inter.send(content=content, embed=embed)

def get_guild(ctx_or_inter):
    if isinstance(ctx_or_inter, discord.Interaction):
        return ctx_or_inter.guild
    return ctx_or_inter.guild

def get_author(ctx_or_inter):
    if isinstance(ctx_or_inter, discord.Interaction):
        return ctx_or_inter.user
    return ctx_or_inter.author

# ══════════════════════════════════════════════════════════════════════════════
#  SHARED LOGIC FUNCTIONS
# ══════════════════════════════════════════════════════════════════════════════

async def _ban(ctx_or_inter, member: discord.Member, reason: str):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    err = check_hierarchy(guild, member)
    if err:
        return await respond(ctx_or_inter, content=err, ephemeral=True)
    try:
        await member.send(f"🔨 You have been **banned** from **{guild.name}**.\nReason: {reason}")
    except Exception:
        pass
    try:
        await member.ban(reason=reason)
    except discord.Forbidden:
        return await respond(ctx_or_inter,
            content="❌ **Missing Permissions**\nI need **Ban Members** and my role must be above theirs.",
            ephemeral=True)
    add_infraction(guild.id, member.id, author.id, "ban", reason)
    e = mod_embed(discord.Color.red(), "🔨 Member Banned", user=member, moderator=author, reason=reason)
    await respond(ctx_or_inter, embed=e)
    await send_log(guild, e)

async def _unban(ctx_or_inter, user_id: int, reason: str):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    try:
        user = await bot.fetch_user(user_id)
        await guild.unban(user, reason=reason)
    except discord.NotFound:
        return await respond(ctx_or_inter, content="❌ User not found or is not banned.", ephemeral=True)
    except discord.Forbidden:
        return await respond(ctx_or_inter, content="❌ Missing **Ban Members** permission.", ephemeral=True)
    add_infraction(guild.id, user_id, author.id, "unban", reason)
    e = mod_embed(discord.Color.green(), "✅ Member Unbanned", user=user, moderator=author, reason=reason)
    await respond(ctx_or_inter, embed=e)
    await send_log(guild, e)

async def _kick(ctx_or_inter, member: discord.Member, reason: str):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    err = check_hierarchy(guild, member)
    if err:
        return await respond(ctx_or_inter, content=err, ephemeral=True)
    try:
        await member.send(f"👢 You have been **kicked** from **{guild.name}**.\nReason: {reason}")
    except Exception:
        pass
    try:
        await member.kick(reason=reason)
    except discord.Forbidden:
        return await respond(ctx_or_inter,
            content="❌ **Missing Permissions**\nI need **Kick Members** and my role must be above theirs.",
            ephemeral=True)
    add_infraction(guild.id, member.id, author.id, "kick", reason)
    e = mod_embed(discord.Color.orange(), "👢 Member Kicked", user=member, moderator=author, reason=reason)
    await respond(ctx_or_inter, embed=e)
    await send_log(guild, e)

async def _mute(ctx_or_inter, member: discord.Member, duration: int, reason: str):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    err = check_hierarchy(guild, member)
    if err:
        return await respond(ctx_or_inter, content=err, ephemeral=True)
    until = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=duration)
    try:
        await member.timeout(until, reason=reason)
    except discord.Forbidden:
        return await respond(ctx_or_inter,
            content="❌ **Missing Permissions**\nI need **Moderate Members** permission.",
            ephemeral=True)
    add_infraction(guild.id, member.id, author.id, "mute", reason)
    e = mod_embed(discord.Color.gold(), "🔇 Member Muted",
                  user=member, moderator=author, duration=f"{duration} minutes", reason=reason)
    await respond(ctx_or_inter, embed=e)
    await send_log(guild, e)

async def _unmute(ctx_or_inter, member: discord.Member):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    try:
        await member.timeout(None)
    except discord.Forbidden:
        return await respond(ctx_or_inter,
            content="❌ **Missing Permissions**\nI need **Moderate Members** permission.",
            ephemeral=True)
    e = mod_embed(discord.Color.green(), "🔊 Member Unmuted", user=member, moderator=author)
    await respond(ctx_or_inter, embed=e)
    await send_log(guild, e)

async def _warn(ctx_or_inter, member: discord.Member, reason: str):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    add_infraction(guild.id, member.id, author.id, "warn", reason)
    total = count_warnings(guild.id, member.id)
    e = mod_embed(discord.Color.yellow(), "⚠️ Member Warned",
                  user=member, moderator=author, reason=reason, total_warnings=total)
    await respond(ctx_or_inter, embed=e)
    await send_log(guild, e)
    try:
        await member.send(f"⚠️ You have been warned in **{guild.name}**.\nReason: {reason}\nTotal warnings: {total}")
    except Exception:
        pass

async def _softban(ctx_or_inter, member: discord.Member, reason: str):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    err = check_hierarchy(guild, member)
    if err:
        return await respond(ctx_or_inter, content=err, ephemeral=True)
    try:
        await member.ban(reason=reason, delete_message_days=7)
        await guild.unban(member)
    except discord.Forbidden:
        return await respond(ctx_or_inter,
            content="❌ **Missing Permissions**\nI need **Ban Members** and my role must be above theirs.",
            ephemeral=True)
    add_infraction(guild.id, member.id, author.id, "softban", reason)
    e = mod_embed(discord.Color.orange(), "💨 Member Softbanned", user=member, moderator=author, reason=reason)
    await respond(ctx_or_inter, embed=e)
    await send_log(guild, e)

async def _warnings(ctx_or_inter, member: discord.Member):
    guild = get_guild(ctx_or_inter)
    docs = list(infractions_col.find({"guild_id": guild.id, "user_id": member.id, "action": "warn"})
                .sort("timestamp", -1).limit(10))
    if not docs:
        return await respond(ctx_or_inter, content=f"✅ {member.mention} has no warnings.")
    e = discord.Embed(title=f"⚠️ Warnings for {member}", color=discord.Color.yellow())
    for i, d in enumerate(docs, 1):
        mod = guild.get_member(d["mod_id"]) or d["mod_id"]
        e.add_field(name=f"#{i} — {d['timestamp'].strftime('%Y-%m-%d')}",
                    value=f"Reason: {d['reason']}\nMod: {mod}", inline=False)
    await respond(ctx_or_inter, embed=e)

async def _modlogs(ctx_or_inter, member: discord.Member):
    guild = get_guild(ctx_or_inter)
    docs = list(infractions_col.find({"guild_id": guild.id, "user_id": member.id})
                .sort("timestamp", -1).limit(15))
    if not docs:
        return await respond(ctx_or_inter, content=f"✅ {member.mention} has no moderation history.")
    e = discord.Embed(title=f"📋 Mod Logs for {member}", color=discord.Color.blurple())
    for d in docs:
        mod = guild.get_member(d["mod_id"]) or d["mod_id"]
        e.add_field(name=f"{d['action'].upper()} — {d['timestamp'].strftime('%Y-%m-%d %H:%M')}",
                    value=f"Reason: {d['reason']}\nMod: {mod}", inline=False)
    await respond(ctx_or_inter, embed=e)

async def _userinfo(ctx_or_inter, member: discord.Member):
    roles = [r.mention for r in member.roles if r.name != "@everyone"]
    e = discord.Embed(title=f"👤 {member}", color=member.color,
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.set_thumbnail(url=member.display_avatar.url)
    e.add_field(name="ID", value=member.id)
    e.add_field(name="Joined", value=member.joined_at.strftime("%Y-%m-%d") if member.joined_at else "N/A")
    e.add_field(name="Created", value=member.created_at.strftime("%Y-%m-%d"))
    e.add_field(name="Roles", value=", ".join(roles) or "None", inline=False)
    e.add_field(name="Warnings", value=count_warnings(get_guild(ctx_or_inter).id, member.id))
    await respond(ctx_or_inter, embed=e)

async def _serverinfo(ctx_or_inter):
    g = get_guild(ctx_or_inter)
    e = discord.Embed(title=f"🏠 {g.name}", color=discord.Color.blurple(),
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    if g.icon:
        e.set_thumbnail(url=g.icon.url)
    e.add_field(name="Owner", value=g.owner)
    e.add_field(name="Members", value=g.member_count)
    e.add_field(name="Channels", value=len(g.channels))
    e.add_field(name="Roles", value=len(g.roles))
    e.add_field(name="Created", value=g.created_at.strftime("%Y-%m-%d"))
    await respond(ctx_or_inter, embed=e)

async def _clear(ctx_or_inter, amount: int):
    if isinstance(ctx_or_inter, discord.Interaction):
        ch = ctx_or_inter.channel
        await ctx_or_inter.response.defer(ephemeral=True)
        deleted = await ch.purge(limit=amount)
        await ctx_or_inter.followup.send(f"🧹 Deleted {len(deleted)} messages.", ephemeral=True)
    else:
        deleted = await ctx_or_inter.channel.purge(limit=amount + 1)
        await ctx_or_inter.send(f"🧹 Deleted {len(deleted)-1} messages.", delete_after=5)

async def _slowmode(ctx_or_inter, seconds: int):
    if isinstance(ctx_or_inter, discord.Interaction):
        ch = ctx_or_inter.channel
    else:
        ch = ctx_or_inter.channel
    await ch.edit(slowmode_delay=seconds)
    msg = "✅ Slowmode disabled." if seconds == 0 else f"⏱️ Slowmode set to {seconds}s."
    await respond(ctx_or_inter, content=msg)

async def _lock(ctx_or_inter, channel: discord.TextChannel = None):
    if isinstance(ctx_or_inter, discord.Interaction):
        ch = channel or ctx_or_inter.channel
    else:
        ch = channel or ctx_or_inter.channel
    ow = ch.overwrites_for(get_guild(ctx_or_inter).default_role)
    ow.send_messages = False
    await ch.set_permissions(get_guild(ctx_or_inter).default_role, overwrite=ow)
    await respond(ctx_or_inter, content=f"🔒 {ch.mention} locked.")

async def _unlock(ctx_or_inter, channel: discord.TextChannel = None):
    if isinstance(ctx_or_inter, discord.Interaction):
        ch = channel or ctx_or_inter.channel
    else:
        ch = channel or ctx_or_inter.channel
    ow = ch.overwrites_for(get_guild(ctx_or_inter).default_role)
    ow.send_messages = None
    await ch.set_permissions(get_guild(ctx_or_inter).default_role, overwrite=ow)
    await respond(ctx_or_inter, content=f"🔓 {ch.mention} unlocked.")

async def _hide(ctx_or_inter, channel: discord.TextChannel = None):
    if isinstance(ctx_or_inter, discord.Interaction):
        ch = channel or ctx_or_inter.channel
    else:
        ch = channel or ctx_or_inter.channel
    ow = ch.overwrites_for(get_guild(ctx_or_inter).default_role)
    ow.view_channel = False
    await ch.set_permissions(get_guild(ctx_or_inter).default_role, overwrite=ow)
    await respond(ctx_or_inter, content=f"👁️ {ch.mention} hidden.")

async def _unhide(ctx_or_inter, channel: discord.TextChannel = None):
    if isinstance(ctx_or_inter, discord.Interaction):
        ch = channel or ctx_or_inter.channel
    else:
        ch = channel or ctx_or_inter.channel
    ow = ch.overwrites_for(get_guild(ctx_or_inter).default_role)
    ow.view_channel = None
    await ch.set_permissions(get_guild(ctx_or_inter).default_role, overwrite=ow)
    await respond(ctx_or_inter, content=f"👁️ {ch.mention} visible.")

async def _channelcreate(ctx_or_inter, name: str, category_id: int = None):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    category = None
    if category_id:
        fetched = guild.get_channel(category_id)
        if fetched is None or not isinstance(fetched, discord.CategoryChannel):
            return await respond(ctx_or_inter,
                content=(f"❌ No category found with ID `{category_id}`.\n"
                         "Enable **Developer Mode** → right-click category → **Copy ID**."),
                ephemeral=True)
        category = fetched
    try:
        channel = await guild.create_text_channel(name, category=category)
    except discord.Forbidden:
        return await respond(ctx_or_inter,
            content="❌ **Missing Permissions**\nI need **Manage Channels** permission.", ephemeral=True)
    e = discord.Embed(title="📢 Channel Created", color=discord.Color.green(),
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.add_field(name="Channel", value=channel.mention)
    e.add_field(name="Category", value=category.name if category else "None")
    e.add_field(name="Channel ID", value=f"`{channel.id}`")
    e.add_field(name="Created By", value=author.mention)
    await respond(ctx_or_inter, embed=e)
    await send_log(guild, e)

async def _deletechannel(ctx_or_inter, channel: discord.TextChannel = None):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    if isinstance(ctx_or_inter, discord.Interaction):
        ch = channel or ctx_or_inter.channel
    else:
        ch = channel or ctx_or_inter.channel
    ch_name = ch.name
    deleting_current = (ch == (ctx_or_inter.channel if isinstance(ctx_or_inter, discord.Interaction) else ctx_or_inter.channel))
    try:
        await ch.delete(reason=f"Deleted by {author}")
    except discord.Forbidden:
        return await respond(ctx_or_inter,
            content="❌ **Missing Permissions**\nI need **Manage Channels** permission.", ephemeral=True)
    except discord.HTTPException as ex:
        return await respond(ctx_or_inter, content=f"❌ Failed to delete channel: `{ex}`", ephemeral=True)
    e = discord.Embed(title="🗑️ Channel Deleted", color=discord.Color.red(),
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.add_field(name="Channel", value=f"`#{ch_name}`")
    e.add_field(name="Deleted By", value=author.mention)
    if not deleting_current:
        await respond(ctx_or_inter, embed=e)
    await send_log(guild, e)

async def _rolecreate(ctx_or_inter, name: str, colour: str = None):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    role_colour = discord.Color.default()
    colour_display = "Default"
    if colour:
        colour_clean = colour.lstrip("#").strip().lower()
        named = {
            "red": discord.Color.red(), "blue": discord.Color.blue(),
            "green": discord.Color.green(), "yellow": discord.Color.yellow(),
            "orange": discord.Color.orange(), "purple": discord.Color.purple(),
            "magenta": discord.Color.magenta(), "gold": discord.Color.gold(),
            "teal": discord.Color.teal(), "blurple": discord.Color.blurple(),
            "white": discord.Color.from_rgb(255, 255, 255),
            "black": discord.Color.from_rgb(0, 0, 0),
            "pink": discord.Color.from_rgb(255, 105, 180),
            "cyan": discord.Color.from_rgb(0, 255, 255),
            "lime": discord.Color.from_rgb(0, 255, 0),
        }
        if colour_clean in named:
            role_colour = named[colour_clean]
            colour_display = colour_clean.title()
        else:
            try:
                hex_val = int(colour_clean, 16)
                if 0 <= hex_val <= 0xFFFFFF:
                    role_colour = discord.Color(hex_val)
                    colour_display = f"#{colour_clean.upper()}"
                else:
                    return await respond(ctx_or_inter, content="❌ Invalid colour value.", ephemeral=True)
            except ValueError:
                return await respond(ctx_or_inter,
                    content="❌ Invalid colour. Use hex like `#ff0000` or a name: "
                            "`red` `blue` `green` `yellow` `orange` `purple` `magenta` "
                            "`gold` `teal` `blurple` `white` `black` `pink` `cyan` `lime`",
                    ephemeral=True)
    try:
        role = await guild.create_role(name=name, color=role_colour)
    except discord.Forbidden:
        return await respond(ctx_or_inter,
            content="❌ **Missing Permissions**\nI need **Manage Roles** permission.", ephemeral=True)
    e = discord.Embed(title="🎨 Role Created", color=role_colour,
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.add_field(name="Role", value=role.mention)
    e.add_field(name="Colour", value=colour_display)
    e.add_field(name="Created By", value=author.mention)
    await respond(ctx_or_inter, embed=e)
    await send_log(guild, e)

def find_role_by_name(guild: discord.Guild, name: str):
    return discord.utils.find(lambda r: r.name.lower() == name.lower(), guild.roles)

async def _role_add(ctx_or_inter, member: discord.Member, role: discord.Role):
    try:
        await member.add_roles(role)
    except discord.Forbidden:
        return await respond(ctx_or_inter,
            content="❌ **Missing Permissions**\nI need **Manage Roles** and my role must be above the target role.",
            ephemeral=True)
    await respond(ctx_or_inter, content=f"✅ Added **{role.name}** to {member.mention}.")

async def _role_remove(ctx_or_inter, member: discord.Member, role: discord.Role):
    try:
        await member.remove_roles(role)
    except discord.Forbidden:
        return await respond(ctx_or_inter,
            content="❌ **Missing Permissions**\nI need **Manage Roles** and my role must be above the target role.",
            ephemeral=True)
    await respond(ctx_or_inter, content=f"✅ Removed **{role.name}** from {member.mention}.")

async def _announce(ctx_or_inter, channel: discord.TextChannel, message: str):
    await channel.send(message)
    await respond(ctx_or_inter, content=f"📢 Sent to {channel.mention}.")

async def _poll(ctx_or_inter, question: str):
    e = discord.Embed(title="📊 Poll", description=question, color=discord.Color.blurple())
    if isinstance(ctx_or_inter, discord.Interaction):
        await ctx_or_inter.response.send_message(embed=e)
        msg = await ctx_or_inter.original_response()
    else:
        msg = await ctx_or_inter.send(embed=e)
    await msg.add_reaction("✅")
    await msg.add_reaction("❌")

async def _report(ctx_or_inter, member: discord.Member, reason: str):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    cfg = get_config(guild.id)
    log_ch_id = cfg.get("log_channel")
    if not log_ch_id:
        return await respond(ctx_or_inter,
            content="⚠️ No log channel set. Ask an admin to run `/setlogchannel`.", ephemeral=True)
    ch = guild.get_channel(int(log_ch_id))
    if ch:
        e = mod_embed(discord.Color.red(), "🚨 User Report",
                      reported=member, reported_by=author, reason=reason)
        await ch.send(embed=e)
    await respond(ctx_or_inter, content="✅ Report submitted to moderators.", ephemeral=True)

# ══════════════════════════════════════════════════════════════════════════════
#  INVITE TRACKING  (helpers)
# ══════════════════════════════════════════════════════════════════════════════

def _is_fake(member: discord.Member) -> bool:
    """Account created less than 3 months ago is considered fake/suspicious."""
    age = datetime.datetime.now(datetime.timezone.utc) - member.created_at
    return age.days < 90

def _get_invite_doc(guild_id: int, user_id: int) -> dict:
    return invites_col.find_one({"guild_id": guild_id, "user_id": user_id}) or {
        "guild_id": guild_id, "user_id": user_id,
        "joins": 0, "left": 0, "fake": 0, "rejoins": 0,
        "invited_users": [],   # list of user_ids this person invited (still in server)
        "inviter_id": None,
    }

def _save_invite_doc(doc: dict):
    invites_col.update_one(
        {"guild_id": doc["guild_id"], "user_id": doc["user_id"]},
        {"$set": doc},
        upsert=True,
    )

def _real_invites(doc: dict) -> int:
    """joins - left - fake"""
    return max(0, doc.get("joins", 0) - doc.get("left", 0) - doc.get("fake", 0))

async def _cache_invites(guild: discord.Guild):
    try:
        invites = await guild.fetch_invites()
        invite_cache[guild.id] = {inv.code: inv.uses for inv in invites}
    except Exception:
        invite_cache[guild.id] = {}

async def _find_inviter(guild: discord.Guild) -> discord.Invite | None:
    """Compare cached uses vs current uses to find which invite was used."""
    try:
        current = await guild.fetch_invites()
    except Exception:
        return None
    cached = invite_cache.get(guild.id, {})
    for inv in current:
        if inv.uses > cached.get(inv.code, 0):
            return inv
    return None

# Shared logic for displaying invites embed
async def _invites(ctx_or_inter, member: discord.Member = None):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    target = member or author
    doc = _get_invite_doc(guild.id, target.id)
    real = _real_invites(doc)
    joins   = doc.get("joins",   0)
    left    = doc.get("left",    0)
    fake    = doc.get("fake",    0)
    rejoins = doc.get("rejoins", 0)
    now = datetime.datetime.now(datetime.timezone.utc)
    e = discord.Embed(
        title="Invite log",
        color=discord.Color.from_rgb(0, 200, 220),
        timestamp=now,
    )
    e.set_thumbnail(url=target.display_avatar.url)
    e.description = (
        f"**》 {target.display_name} has {real} invite{'s' if real != 1 else ''}**\n\u200b"
    )
    e.add_field(name="Joins",   value=f": {joins}",           inline=False)
    e.add_field(name="Left",    value=f": {left}",            inline=False)
    e.add_field(name="Fake",    value=f": {fake}",            inline=False)
    e.add_field(name="Rejoins", value=f": {rejoins} (7d)",    inline=False)
    e.set_footer(text=f"Requested by {author.display_name} | Today at {now.strftime('%I:%M %p').lstrip('0')}")
    await respond(ctx_or_inter, embed=e)

async def _invited(ctx_or_inter, member: discord.Member = None):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    target = member or author
    doc = _get_invite_doc(guild.id, target.id)
    uid_list = doc.get("invited_users", [])
    if not uid_list:
        e = discord.Embed(
            description=f"📋 **{target.display_name}** hasn't invited anyone currently in the server.",
            color=discord.Color.from_rgb(0, 200, 220),
        )
        return await respond(ctx_or_inter, embed=e)
    mentions = []
    for uid in uid_list:
        m = guild.get_member(uid)
        mentions.append(m.mention if m else f"`{uid}`")
    e = discord.Embed(
        title=f"👥 Invited by {target.display_name}",
        description="\n".join(f"• {m}" for m in mentions),
        color=discord.Color.from_rgb(0, 200, 220),
        timestamp=datetime.datetime.now(datetime.timezone.utc),
    )
    e.set_thumbnail(url=target.display_avatar.url)
    e.set_footer(text=f"{len(mentions)} user{'s' if len(mentions) != 1 else ''} currently in server")
    await respond(ctx_or_inter, embed=e)

async def _inviter(ctx_or_inter, member: discord.Member = None):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    target = member or author
    doc = _get_invite_doc(guild.id, target.id)
    inviter_id = doc.get("inviter_id")
    if not inviter_id:
        e = discord.Embed(
            description=f"❓ No inviter recorded for **{target.display_name}**.\nThey may have joined before invite tracking was enabled.",
            color=discord.Color.from_rgb(0, 200, 220),
        )
        return await respond(ctx_or_inter, embed=e)
    inviter = guild.get_member(inviter_id) or await bot.fetch_user(inviter_id)
    inviter_mention = inviter.mention if isinstance(inviter, discord.Member) else f"**{inviter}**"
    e = discord.Embed(
        title="🔗 Invite Source",
        description=f"{target.mention} was invited by {inviter_mention}",
        color=discord.Color.from_rgb(0, 200, 220),
        timestamp=datetime.datetime.now(datetime.timezone.utc),
    )
    e.set_thumbnail(url=target.display_avatar.url)
    await respond(ctx_or_inter, embed=e)

async def _resetinvites(ctx_or_inter, member: discord.Member):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    if not get_author(ctx_or_inter).guild_permissions.administrator:
        return await respond(ctx_or_inter, content="❌ Admins only.", ephemeral=True)
    invites_col.update_one(
        {"guild_id": guild.id, "user_id": member.id},
        {"$set": {"joins": 0, "left": 0, "fake": 0, "rejoins": 0, "invited_users": []}},
        upsert=True,
    )
    e = discord.Embed(
        description=f"✅ Invite stats for {member.mention} have been reset.",
        color=discord.Color.green(),
    )
    await respond(ctx_or_inter, embed=e)

async def _resetallinvites(ctx_or_inter):
    guild = get_guild(ctx_or_inter)
    if not get_author(ctx_or_inter).guild_permissions.administrator:
        return await respond(ctx_or_inter, content="❌ Admins only.", ephemeral=True)
    result = invites_col.delete_many({"guild_id": guild.id})
    e = discord.Embed(
        title="🗑️ All Invites Reset",
        description=f"✅ Cleared invite stats for **{result.deleted_count}** user record(s) in this server.",
        color=discord.Color.red(),
        timestamp=datetime.datetime.now(datetime.timezone.utc),
    )
    e.set_footer(text=f"Reset by {get_author(ctx_or_inter).display_name}")
    await respond(ctx_or_inter, embed=e)

# ══════════════════════════════════════════════════════════════════════════════
#  AUTORESPONDER
# ══════════════════════════════════════════════════════════════════════════════

async def _autoresponder(ctx_or_inter, trigger: str, message: str):
    guild = get_guild(ctx_or_inter)
    trigger_lower = trigger.lower()
    autoresponders_col.update_one(
        {"guild_id": guild.id, "trigger": trigger_lower},
        {"$set": {"response": message}},
        upsert=True,
    )
    e = discord.Embed(title="🤖 Autoresponder Set", color=discord.Color.blurple())
    e.add_field(name="Trigger", value=f"`{trigger}`", inline=False)
    e.add_field(name="Response", value=message, inline=False)
    await respond(ctx_or_inter, embed=e)

async def _autoresponder_remove(ctx_or_inter, trigger: str):
    guild = get_guild(ctx_or_inter)
    result = autoresponders_col.delete_one({"guild_id": guild.id, "trigger": trigger.lower()})
    if result.deleted_count:
        await respond(ctx_or_inter, content=f"✅ Autoresponder for `{trigger}` removed.")
    else:
        await respond(ctx_or_inter, content=f"❌ No autoresponder found for trigger `{trigger}`.", ephemeral=True)

async def _autoresponder_list(ctx_or_inter):
    guild = get_guild(ctx_or_inter)
    docs = list(autoresponders_col.find({"guild_id": guild.id}))
    if not docs:
        return await respond(ctx_or_inter, content="ℹ️ No autoresponders set for this server.")
    e = discord.Embed(title="🤖 Autoresponders", color=discord.Color.blurple())
    for doc in docs[:25]:
        e.add_field(name=f"`{doc['trigger']}`", value=doc["response"], inline=False)
    await respond(ctx_or_inter, embed=e)

# ══════════════════════════════════════════════════════════════════════════════
#  AUTOPURGE
# ══════════════════════════════════════════════════════════════════════════════

def _parse_duration(raw: str) -> int | None:
    """Parse a duration string like 10m, 2h, 1d into seconds. Returns None on failure."""
    raw = raw.strip().lower()
    if raw.endswith("m"):
        try:
            return int(raw[:-1]) * 60
        except ValueError:
            return None
    elif raw.endswith("h"):
        try:
            return int(raw[:-1]) * 3600
        except ValueError:
            return None
    elif raw.endswith("d"):
        try:
            return int(raw[:-1]) * 86400
        except ValueError:
            return None
    return None

async def _autopurge(ctx_or_inter, channel: discord.TextChannel, timer: str):
    guild = get_guild(ctx_or_inter)
    seconds = _parse_duration(timer)
    if seconds is None or seconds < 60:
        return await respond(
            ctx_or_inter,
            content="❌ Invalid duration. Use `m` (minutes), `h` (hours), or `d` (days). Minimum is 1m.\nExample: `10m`, `2h`, `1d`",
            ephemeral=True,
        )
    autopurge_col.update_one(
        {"guild_id": guild.id, "channel_id": channel.id},
        {"$set": {"interval_seconds": seconds, "timer_str": timer, "last_purge": datetime.datetime.now(datetime.timezone.utc)}},
        upsert=True,
    )
    e = discord.Embed(title="🗑️ Autopurge Set", color=discord.Color.orange())
    e.add_field(name="Channel", value=channel.mention, inline=True)
    e.add_field(name="Interval", value=timer, inline=True)
    e.add_field(name="Note", value="The channel will be purged every interval.", inline=False)
    await respond(ctx_or_inter, embed=e)

async def _autopurge_remove(ctx_or_inter, channel: discord.TextChannel):
    guild = get_guild(ctx_or_inter)
    result = autopurge_col.delete_one({"guild_id": guild.id, "channel_id": channel.id})
    if result.deleted_count:
        await respond(ctx_or_inter, content=f"✅ Autopurge removed from {channel.mention}.")
    else:
        await respond(ctx_or_inter, content=f"❌ No autopurge found for {channel.mention}.", ephemeral=True)

async def _autopurge_list(ctx_or_inter):
    guild = get_guild(ctx_or_inter)
    docs = list(autopurge_col.find({"guild_id": guild.id}))
    if not docs:
        return await respond(ctx_or_inter, content="ℹ️ No autopurge schedules set for this server.")
    e = discord.Embed(title="🗑️ Autopurge Schedules", color=discord.Color.orange())
    for doc in docs:
        ch = guild.get_channel(doc["channel_id"])
        ch_mention = ch.mention if ch else f"`#{doc['channel_id']}`"
        e.add_field(name=ch_mention, value=f"Every `{doc.get('timer_str', '?')}`", inline=False)
    await respond(ctx_or_inter, embed=e)

async def _run_autopurge_loop():
    """Background task: checks and purges channels on schedule."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            now = datetime.datetime.now(datetime.timezone.utc)
            docs = list(autopurge_col.find({}))
            for doc in docs:
                last = doc.get("last_purge")
                if last is None:
                    last = now
                # Make sure last is timezone-aware
                if last.tzinfo is None:
                    last = last.replace(tzinfo=datetime.timezone.utc)
                interval = doc.get("interval_seconds", 3600)
                if (now - last).total_seconds() >= interval:
                    guild = bot.get_guild(doc["guild_id"])
                    if guild is None:
                        continue
                    channel = guild.get_channel(doc["channel_id"])
                    if channel is None:
                        continue
                    try:
                        await channel.purge(limit=None)
                        autopurge_col.update_one(
                            {"_id": doc["_id"]},
                            {"$set": {"last_purge": now}},
                        )
                    except Exception:
                        pass
        except Exception:
            pass
        await asyncio.sleep(30)  # Check every 30 seconds

# ══════════════════════════════════════════════════════════════════════════════
#  EVENTS
# ══════════════════════════════════════════════════════════════════════════════

@bot.event
async def on_ready():
    print(f"✅ Logged in as {bot.user} ({bot.user.id})")

    # ── Restore persistent config from MongoDB ─────────────────────────────
    all_configs = list(config_col.find({}))
    for cfg in all_configs:
        # Restore custom prefix per guild
        prefix = cfg.get("prefix")
        if prefix:
            bot.command_prefix = prefix

        # Restore bot status (global — last guild with a status wins)
        status_text = cfg.get("bot_status")
        status_type = cfg.get("bot_status_type", "playing")
        if status_text:
            atype = {
                "playing": discord.ActivityType.playing,
                "watching": discord.ActivityType.watching,
                "listening": discord.ActivityType.listening,
                "competing": discord.ActivityType.competing,
            }.get(status_type, discord.ActivityType.playing)
            await bot.change_presence(activity=discord.Activity(type=atype, name=status_text))

    print(f"   Restored config for {len(all_configs)} guild(s)")

    try:
        synced = await bot.tree.sync()
        print(f"   Synced {len(synced)} slash commands")
    except Exception as e:
        print(f"   Slash sync error: {e}")

    # Start autopurge background loop
    bot.loop.create_task(_run_autopurge_loop())

    # Cache current invite uses for all guilds
    for guild in bot.guilds:
        await _cache_invites(guild)

@bot.event
async def on_member_join(member: discord.Member):
    cfg = get_config(member.guild.id)
    autorole_id = cfg.get("autorole")
    if autorole_id:
        role = member.guild.get_role(int(autorole_id))
        if role:
            try:
                await member.add_roles(role)
            except Exception:
                pass
    welcome_ch_id = cfg.get("welcome_channel")
    if welcome_ch_id:
        ch = member.guild.get_channel(int(welcome_ch_id))
        if ch:
            await ch.send(f"👋 Welcome to **{member.guild.name}**, {member.mention}!")

    # ── Invite tracking ────────────────────────────────────────────────────
    used_invite = await _find_inviter(member.guild)
    fake = _is_fake(member)
    # Check if this member has joined before (rejoin)
    member_doc = _get_invite_doc(member.guild.id, member.id)
    is_rejoin = member_doc.get("joins", 0) > 0

    if used_invite and used_invite.inviter:
        inviter_id = used_invite.inviter.id
        inv_doc = _get_invite_doc(member.guild.id, inviter_id)
        inv_doc["joins"] = inv_doc.get("joins", 0) + 1
        if fake:
            inv_doc["fake"] = inv_doc.get("fake", 0) + 1
        if is_rejoin:
            inv_doc["rejoins"] = inv_doc.get("rejoins", 0) + 1
        invited = inv_doc.get("invited_users", [])
        if member.id not in invited:
            invited.append(member.id)
        inv_doc["invited_users"] = invited
        _save_invite_doc(inv_doc)

        # Record who invited this member
        member_doc["inviter_id"] = inviter_id
        _save_invite_doc(member_doc)

    # Re-cache invites
    await _cache_invites(member.guild)

@bot.event
async def on_member_remove(member: discord.Member):
    # Decrement inviter's left count
    member_doc = _get_invite_doc(member.guild.id, member.id)
    inviter_id = member_doc.get("inviter_id")
    if inviter_id:
        inv_doc = _get_invite_doc(member.guild.id, inviter_id)
        inv_doc["left"] = inv_doc.get("left", 0) + 1
        # Remove from invited_users list
        invited = inv_doc.get("invited_users", [])
        if member.id in invited:
            invited.remove(member.id)
        inv_doc["invited_users"] = invited
        _save_invite_doc(inv_doc)

@bot.event
async def on_guild_join(guild: discord.Guild):
    await _cache_invites(guild)

@bot.event
async def on_invite_create(invite: discord.Invite):
    if invite.guild:
        await _cache_invites(invite.guild)

@bot.event
async def on_invite_delete(invite: discord.Invite):
    if invite.guild:
        await _cache_invites(invite.guild)

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    cfg = get_config(message.guild.id)
    content_lower = message.content.lower()
    filtered = cfg.get("filtered_words", [])
    if any(w in content_lower for w in filtered):
        try:
            await message.delete()
            await message.channel.send(
                f"🚫 {message.author.mention}, that word is not allowed here.", delete_after=5)
        except Exception:
            pass
        return
    if cfg.get("antiinvite") and "discord.gg/" in content_lower:
        if not message.author.guild_permissions.manage_messages:
            try:
                await message.delete()
                await message.channel.send(
                    f"🔗 {message.author.mention}, invite links are not allowed.", delete_after=5)
            except Exception:
                pass
            return
    # Sticky messages
    sticky = config_col.find_one({"guild_id": message.guild.id, "sticky_channel": message.channel.id})
    if sticky:
        # Delete previous sticky bot message if stored
        prev_id = sticky.get("sticky_msg_id")
        if prev_id:
            try:
                prev = await message.channel.fetch_message(prev_id)
                await prev.delete()
            except Exception:
                pass
        sent = await message.channel.send(f"📌 {sticky['sticky_text']}")
        config_col.update_one(
            {"guild_id": message.guild.id, "sticky_channel": message.channel.id},
            {"$set": {"sticky_msg_id": sent.id}}
        )

    # Autoresponders
    ar_doc = autoresponders_col.find_one({"guild_id": message.guild.id, "trigger": content_lower})
    if ar_doc:
        try:
            await message.channel.send(ar_doc["response"])
        except Exception:
            pass

    await bot.process_commands(message)

# ══════════════════════════════════════════════════════════════════════════════
#  PREFIX COMMANDS  (!command)
# ══════════════════════════════════════════════════════════════════════════════

@bot.command()
async def ban(ctx, member: discord.Member, *, reason="No reason provided"):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _ban(ctx, member, reason)

@bot.command()
async def unban(ctx, user_id: int, *, reason="No reason provided"):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _unban(ctx, user_id, reason)

@bot.command()
async def kick(ctx, member: discord.Member, *, reason="No reason provided"):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _kick(ctx, member, reason)

@bot.command()
async def mute(ctx, member: discord.Member, duration: int = 10, *, reason="No reason provided"):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _mute(ctx, member, duration, reason)

@bot.command()
async def unmute(ctx, member: discord.Member):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _unmute(ctx, member)

@bot.command()
async def warn(ctx, member: discord.Member, *, reason="No reason provided"):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _warn(ctx, member, reason)

@bot.command()
async def softban(ctx, member: discord.Member, *, reason="Softban"):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _softban(ctx, member, reason)

@bot.command()
async def warnings(ctx, member: discord.Member):
    await _warnings(ctx, member)

@bot.command()
async def modlogs(ctx, member: discord.Member):
    await _modlogs(ctx, member)

@bot.command()
async def userinfo(ctx, member: discord.Member = None):
    await _userinfo(ctx, member or ctx.author)

@bot.command()
async def serverinfo(ctx):
    await _serverinfo(ctx)

@bot.command()
async def clear(ctx, amount: int = 10):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _clear(ctx, amount)

@bot.command()
async def purge(ctx, member: discord.Member, amount: int = 20):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    deleted = await ctx.channel.purge(limit=200, check=lambda m: m.author == member)
    await ctx.send(f"🧹 Deleted {len(deleted)} messages from {member.mention}.", delete_after=5)

@bot.command()
async def purgebot(ctx, amount: int = 20):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    deleted = await ctx.channel.purge(limit=200, check=lambda m: m.author.bot)
    await ctx.send(f"🧹 Deleted {len(deleted)} bot messages.", delete_after=5)

@bot.command()
async def slowmode(ctx, seconds: int = 0):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _slowmode(ctx, seconds)

@bot.command()
async def lock(ctx, channel: discord.TextChannel = None):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _lock(ctx, channel)

@bot.command()
async def unlock(ctx, channel: discord.TextChannel = None):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _unlock(ctx, channel)

@bot.command()
async def lockdown(ctx):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    for ch in ctx.guild.text_channels:
        try:
            ow = ch.overwrites_for(ctx.guild.default_role)
            ow.send_messages = False
            await ch.set_permissions(ctx.guild.default_role, overwrite=ow)
        except Exception:
            pass
    await ctx.send("🔒 **Server lockdown activated.**")

@bot.command()
async def hide(ctx, channel: discord.TextChannel = None):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _hide(ctx, channel)

@bot.command()
async def unhide(ctx, channel: discord.TextChannel = None):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _unhide(ctx, channel)

@bot.command()
async def nuke(ctx):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    ch = ctx.channel
    new_ch = await ch.clone(reason=f"Nuked by {ctx.author}")
    await ch.delete()
    await new_ch.send("💥 Channel has been nuked!")

@bot.command()
async def channelcreate(ctx, name: str, category_id: int = None):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _channelcreate(ctx, name, category_id)

@bot.command()
async def deletechannel(ctx, channel: discord.TextChannel = None):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _deletechannel(ctx, channel)

@bot.command()
async def rolecreate(ctx, name: str, colour: str = None):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _rolecreate(ctx, name, colour)

@bot.group(name="filter", invoke_without_command=True)
async def filter_group(ctx):
    await ctx.send("Usage: `!filter add <word>` | `!filter remove <word>` | `!filter list`")

@filter_group.command(name="add")
async def filter_add(ctx, *, word: str):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    config_col.update_one({"guild_id": ctx.guild.id},
                          {"$addToSet": {"filtered_words": word.lower()}}, upsert=True)
    await ctx.send(f"✅ Added `{word.lower()}` to word filter.")

@filter_group.command(name="remove")
async def filter_remove(ctx, *, word: str):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    config_col.update_one({"guild_id": ctx.guild.id},
                          {"$pull": {"filtered_words": word.lower()}})
    await ctx.send(f"✅ Removed `{word.lower()}` from word filter.")

@filter_group.command(name="list")
async def filter_list(ctx):
    cfg = get_config(ctx.guild.id)
    words = cfg.get("filtered_words", [])
    await ctx.send(f"🚫 Filtered: `{'`, `'.join(words)}`" if words else "No filtered words set.")

@bot.command()
async def antiinvite(ctx, state: str = "enable"):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    enabled = state.lower() in ("enable", "on", "true", "1")
    set_config(ctx.guild.id, "antiinvite", enabled)
    await ctx.send(f"✅ Anti-invite {'**enabled**' if enabled else '**disabled**'}.")

@bot.group(name="role", invoke_without_command=True)
async def role_group(ctx):
    await ctx.send("Usage: `!role add @user RoleName` | `!role remove @user RoleName`")

@role_group.command(name="add")
async def role_add(ctx, member: discord.Member, *, role_name: str):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    role = find_role_by_name(ctx.guild, role_name)
    if not role:
        return await ctx.send(f"❌ Role `{role_name}` not found. Check the exact name and try again.")
    await _role_add(ctx, member, role)

@role_group.command(name="remove")
async def role_remove(ctx, member: discord.Member, *, role_name: str):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    role = find_role_by_name(ctx.guild, role_name)
    if not role:
        return await ctx.send(f"❌ Role `{role_name}` not found. Check the exact name and try again.")
    await _role_remove(ctx, member, role)

@bot.command()
async def setlogchannel(ctx, channel: discord.TextChannel):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("❌ Admins only.")
    set_config(ctx.guild.id, "log_channel", channel.id)
    await ctx.send(f"✅ Log channel → {channel.mention}")

@bot.command()
async def setmodrole(ctx, role: discord.Role):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("❌ Admins only.")
    set_config(ctx.guild.id, "mod_role", role.id)
    await ctx.send(f"✅ Mod role → {role.mention}")

@bot.command()
async def setwelcome(ctx, channel: discord.TextChannel):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("❌ Admins only.")
    set_config(ctx.guild.id, "welcome_channel", channel.id)
    await ctx.send(f"✅ Welcome channel → {channel.mention}")

@bot.command()
async def setautorole(ctx, role: discord.Role):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("❌ Admins only.")
    set_config(ctx.guild.id, "autorole", role.id)
    await ctx.send(f"✅ Auto-role → {role.mention}")

@bot.command()
async def setprefix(ctx, prefix: str):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("❌ Admins only.")
    set_config(ctx.guild.id, "prefix", prefix)
    bot.command_prefix = prefix
    await ctx.send(f"✅ Prefix changed to `{prefix}`.")

@bot.command()
async def ping(ctx):
    await ctx.send(f"🏓 Pong! `{round(bot.latency * 1000)}ms`")

@bot.command()
async def announce(ctx, channel: discord.TextChannel, *, message: str):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _announce(ctx, channel, message)

@bot.command()
async def poll(ctx, *, question: str):
    await _poll(ctx, question)

@bot.command()
async def report(ctx, member: discord.Member, *, reason: str):
    await _report(ctx, member, reason)

@bot.command(name="help")
async def help_cmd(ctx):
    e = discord.Embed(title="🛡️ Moderation Bot Commands", color=discord.Color.blurple(),
                      description="Works with both `!command` and `/command`")
    cmds = {
        "⚖️ Punishment": "`ban` `unban` `kick` `mute [min]` `unmute` `warn` `softban`",
        "📋 Info": "`warnings` `modlogs` `userinfo` `serverinfo`",
        "🧹 Messages": "`clear [n]` `purge @user` `purgebot` `slowmode [s]`",
        "🔒 Channels": "`lock` `unlock` `lockdown` `hide` `unhide` `nuke`",
        "🏗️ Creation": "`channelcreate <n> [cat_id]` `deletechannel [#ch]` `rolecreate <n> [colour]`",
        "🚫 Filter": "`filter add` `filter remove` `filter list`",
        "👥 Roles": "`role add @user @role` `role remove @user @role`",
        "🔔 Auto-Mod": "`antiinvite <enable/disable>`",
        "⚙️ Config (Admin)": "`setlogchannel` `setmodrole` `setwelcome` `setautorole` `setprefix`",
        "🛠️ Utility": "`ping` `announce` `poll` `report`",
    }
    for cat, val in cmds.items():
        e.add_field(name=cat, value=val, inline=False)
    await ctx.send(embed=e)

# ══════════════════════════════════════════════════════════════════════════════
#  SLASH COMMANDS  (/command)
# ══════════════════════════════════════════════════════════════════════════════

def mod_only(inter: discord.Interaction) -> bool:
    return is_mod_check(inter.user, inter.guild_id)

def admin_only(inter: discord.Interaction) -> bool:
    return inter.user.guild_permissions.administrator

# ── Punishment ─────────────────────────────────────────────────────────────────

@bot.tree.command(name="ban", description="Ban a member from the server")
@app_commands.describe(member="The member to ban", reason="Reason for the ban")
async def slash_ban(inter: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _ban(inter, member, reason)

@bot.tree.command(name="unban", description="Unban a user by their ID")
@app_commands.describe(user_id="The user ID to unban", reason="Reason for the unban")
async def slash_unban(inter: discord.Interaction, user_id: str, reason: str = "No reason provided"):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    try:
        uid = int(user_id)
    except ValueError:
        return await inter.response.send_message("❌ Invalid user ID.", ephemeral=True)
    await _unban(inter, uid, reason)

@bot.tree.command(name="kick", description="Kick a member from the server")
@app_commands.describe(member="The member to kick", reason="Reason for the kick")
async def slash_kick(inter: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _kick(inter, member, reason)

@bot.tree.command(name="mute", description="Timeout (mute) a member")
@app_commands.describe(member="The member to mute", duration="Duration in minutes", reason="Reason")
async def slash_mute(inter: discord.Interaction, member: discord.Member, duration: int = 10, reason: str = "No reason provided"):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _mute(inter, member, duration, reason)

@bot.tree.command(name="unmute", description="Remove timeout from a member")
@app_commands.describe(member="The member to unmute")
async def slash_unmute(inter: discord.Interaction, member: discord.Member):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _unmute(inter, member)

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.describe(member="The member to warn", reason="Reason for the warning")
async def slash_warn(inter: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _warn(inter, member, reason)

@bot.tree.command(name="softban", description="Ban then unban to clear messages")
@app_commands.describe(member="The member to softban", reason="Reason")
async def slash_softban(inter: discord.Interaction, member: discord.Member, reason: str = "Softban"):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _softban(inter, member, reason)

# ── Info ───────────────────────────────────────────────────────────────────────

@bot.tree.command(name="warnings", description="View warnings for a member")
@app_commands.describe(member="The member to check")
async def slash_warnings(inter: discord.Interaction, member: discord.Member):
    await _warnings(inter, member)

@bot.tree.command(name="modlogs", description="View moderation history for a member")
@app_commands.describe(member="The member to check")
async def slash_modlogs(inter: discord.Interaction, member: discord.Member):
    await _modlogs(inter, member)

@bot.tree.command(name="userinfo", description="View info about a member")
@app_commands.describe(member="The member to look up (leave blank for yourself)")
async def slash_userinfo(inter: discord.Interaction, member: discord.Member = None):
    await _userinfo(inter, member or inter.user)

@bot.tree.command(name="serverinfo", description="View server information")
async def slash_serverinfo(inter: discord.Interaction):
    await _serverinfo(inter)

# ── Messages ───────────────────────────────────────────────────────────────────

@bot.tree.command(name="clear", description="Delete messages in bulk")
@app_commands.describe(amount="Number of messages to delete")
async def slash_clear(inter: discord.Interaction, amount: int = 10):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _clear(inter, amount)

@bot.tree.command(name="purge", description="Delete messages from a specific user")
@app_commands.describe(member="The member whose messages to delete", amount="Max messages to scan")
async def slash_purge(inter: discord.Interaction, member: discord.Member, amount: int = 20):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await inter.response.defer(ephemeral=True)
    deleted = await inter.channel.purge(limit=200, check=lambda m: m.author == member)
    await inter.followup.send(f"🧹 Deleted {len(deleted)} messages from {member.mention}.", ephemeral=True)

@bot.tree.command(name="purgebot", description="Delete bot messages")
async def slash_purgebot(inter: discord.Interaction):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await inter.response.defer(ephemeral=True)
    deleted = await inter.channel.purge(limit=200, check=lambda m: m.author.bot)
    await inter.followup.send(f"🧹 Deleted {len(deleted)} bot messages.", ephemeral=True)

@bot.tree.command(name="slowmode", description="Set channel slowmode")
@app_commands.describe(seconds="Slowmode delay in seconds (0 to disable)")
async def slash_slowmode(inter: discord.Interaction, seconds: int = 0):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _slowmode(inter, seconds)

# ── Channel Control ────────────────────────────────────────────────────────────

@bot.tree.command(name="lock", description="Lock a channel")
@app_commands.describe(channel="Channel to lock (defaults to current)")
async def slash_lock(inter: discord.Interaction, channel: discord.TextChannel = None):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _lock(inter, channel)

@bot.tree.command(name="unlock", description="Unlock a channel")
@app_commands.describe(channel="Channel to unlock (defaults to current)")
async def slash_unlock(inter: discord.Interaction, channel: discord.TextChannel = None):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _unlock(inter, channel)

@bot.tree.command(name="lockdown", description="Lock ALL channels in the server")
async def slash_lockdown(inter: discord.Interaction):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await inter.response.defer()
    for ch in inter.guild.text_channels:
        try:
            ow = ch.overwrites_for(inter.guild.default_role)
            ow.send_messages = False
            await ch.set_permissions(inter.guild.default_role, overwrite=ow)
        except Exception:
            pass
    await inter.followup.send("🔒 **Server lockdown activated.**")

@bot.tree.command(name="hide", description="Hide a channel from regular users")
@app_commands.describe(channel="Channel to hide (defaults to current)")
async def slash_hide(inter: discord.Interaction, channel: discord.TextChannel = None):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _hide(inter, channel)

@bot.tree.command(name="unhide", description="Make a channel visible again")
@app_commands.describe(channel="Channel to unhide (defaults to current)")
async def slash_unhide(inter: discord.Interaction, channel: discord.TextChannel = None):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _unhide(inter, channel)

@bot.tree.command(name="nuke", description="Clone and delete this channel (wipes all messages)")
async def slash_nuke(inter: discord.Interaction):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await inter.response.defer()
    ch = inter.channel
    new_ch = await ch.clone(reason=f"Nuked by {inter.user}")
    await ch.delete()
    await new_ch.send("💥 Channel has been nuked!")

# ── Creation / Deletion ────────────────────────────────────────────────────────

@bot.tree.command(name="channelcreate", description="Create a text channel")
@app_commands.describe(name="Channel name", category_id="Category ID (optional, use Copy ID)")
async def slash_channelcreate(inter: discord.Interaction, name: str, category_id: str = None):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    cat_id = None
    if category_id:
        try:
            cat_id = int(category_id)
        except ValueError:
            return await inter.response.send_message("❌ Category ID must be a number.", ephemeral=True)
    await _channelcreate(inter, name, cat_id)

@bot.tree.command(name="deletechannel", description="Delete a channel")
@app_commands.describe(channel="Channel to delete (defaults to current)")
async def slash_deletechannel(inter: discord.Interaction, channel: discord.TextChannel = None):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _deletechannel(inter, channel)

@bot.tree.command(name="rolecreate", description="Create a role with optional colour")
@app_commands.describe(name="Role name", colour="Hex colour (#ff0000) or name (red, blue, gold...)")
async def slash_rolecreate(inter: discord.Interaction, name: str, colour: str = None):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _rolecreate(inter, name, colour)

# ── Filter ─────────────────────────────────────────────────────────────────────

@bot.tree.command(name="filter_add", description="Add a word to the filter list")
@app_commands.describe(word="Word to filter")
async def slash_filter_add(inter: discord.Interaction, word: str):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    config_col.update_one({"guild_id": inter.guild_id},
                          {"$addToSet": {"filtered_words": word.lower()}}, upsert=True)
    await inter.response.send_message(f"✅ Added `{word.lower()}` to word filter.")

@bot.tree.command(name="filter_remove", description="Remove a word from the filter list")
@app_commands.describe(word="Word to remove")
async def slash_filter_remove(inter: discord.Interaction, word: str):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    config_col.update_one({"guild_id": inter.guild_id},
                          {"$pull": {"filtered_words": word.lower()}})
    await inter.response.send_message(f"✅ Removed `{word.lower()}` from word filter.")

@bot.tree.command(name="filter_list", description="List all filtered words")
async def slash_filter_list(inter: discord.Interaction):
    cfg = get_config(inter.guild_id)
    words = cfg.get("filtered_words", [])
    msg = f"🚫 Filtered words: `{'`, `'.join(words)}`" if words else "No filtered words set."
    await inter.response.send_message(msg, ephemeral=True)

# ── Auto-Mod ───────────────────────────────────────────────────────────────────

@bot.tree.command(name="antiinvite", description="Toggle anti-invite link filter")
@app_commands.describe(state="Enable or disable")
@app_commands.choices(state=[
    app_commands.Choice(name="Enable", value="enable"),
    app_commands.Choice(name="Disable", value="disable"),
])
async def slash_antiinvite(inter: discord.Interaction, state: str = "enable"):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    enabled = state == "enable"
    set_config(inter.guild_id, "antiinvite", enabled)
    await inter.response.send_message(f"✅ Anti-invite {'**enabled**' if enabled else '**disabled**'}.")

# ── Roles ──────────────────────────────────────────────────────────────────────

@bot.tree.command(name="role_add", description="Give a role to a member")
@app_commands.describe(member="The member", role="The role to give")
async def slash_role_add(inter: discord.Interaction, member: discord.Member, role: discord.Role):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _role_add(inter, member, role)

@bot.tree.command(name="role_remove", description="Remove a role from a member")
@app_commands.describe(member="The member", role="The role to remove")
async def slash_role_remove(inter: discord.Interaction, member: discord.Member, role: discord.Role):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _role_remove(inter, member, role)

# ── Config (Admin) ─────────────────────────────────────────────────────────────

@bot.tree.command(name="setlogchannel", description="Set the mod log channel (Admin only)")
@app_commands.describe(channel="The channel to send logs to")
async def slash_setlogchannel(inter: discord.Interaction, channel: discord.TextChannel):
    if not admin_only(inter):
        return await inter.response.send_message("❌ Admins only.", ephemeral=True)
    set_config(inter.guild_id, "log_channel", channel.id)
    await inter.response.send_message(f"✅ Log channel → {channel.mention}")

@bot.tree.command(name="setmodrole", description="Set the moderator role (Admin only)")
@app_commands.describe(role="The mod role")
async def slash_setmodrole(inter: discord.Interaction, role: discord.Role):
    if not admin_only(inter):
        return await inter.response.send_message("❌ Admins only.", ephemeral=True)
    set_config(inter.guild_id, "mod_role", role.id)
    await inter.response.send_message(f"✅ Mod role → {role.mention}")

@bot.tree.command(name="setwelcome", description="Set the welcome message channel (Admin only)")
@app_commands.describe(channel="The welcome channel")
async def slash_setwelcome(inter: discord.Interaction, channel: discord.TextChannel):
    if not admin_only(inter):
        return await inter.response.send_message("❌ Admins only.", ephemeral=True)
    set_config(inter.guild_id, "welcome_channel", channel.id)
    await inter.response.send_message(f"✅ Welcome channel → {channel.mention}")

@bot.tree.command(name="setautorole", description="Set the auto-role for new members (Admin only)")
@app_commands.describe(role="The role to auto-assign")
async def slash_setautorole(inter: discord.Interaction, role: discord.Role):
    if not admin_only(inter):
        return await inter.response.send_message("❌ Admins only.", ephemeral=True)
    set_config(inter.guild_id, "autorole", role.id)
    await inter.response.send_message(f"✅ Auto-role → {role.mention}")

# ── Utility ────────────────────────────────────────────────────────────────────

@bot.tree.command(name="ping", description="Check bot latency")
async def slash_ping(inter: discord.Interaction):
    await inter.response.send_message(f"🏓 Pong! `{round(bot.latency * 1000)}ms`")

@bot.tree.command(name="announce", description="Send an announcement to a channel")
@app_commands.describe(channel="Target channel", message="The message to send")
async def slash_announce(inter: discord.Interaction, channel: discord.TextChannel, message: str):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _announce(inter, channel, message)

@bot.tree.command(name="poll", description="Create a yes/no poll")
@app_commands.describe(question="The poll question")
async def slash_poll(inter: discord.Interaction, question: str):
    await _poll(inter, question)

@bot.tree.command(name="report", description="Report a user to the moderators")
@app_commands.describe(member="The member to report", reason="Reason for report")
async def slash_report(inter: discord.Interaction, member: discord.Member, reason: str):
    await _report(inter, member, reason)

@bot.tree.command(name="help", description="Show all available commands")
async def slash_help(inter: discord.Interaction):
    e = discord.Embed(title="🛡️ Moderation Bot Commands", color=discord.Color.blurple(),
                      description="Works with both `!command` and `/command`")
    cmds = {
        "⚖️ Punishment": "`ban` `unban` `kick` `mute [min]` `unmute` `warn` `softban`",
        "📋 Info": "`warnings` `modlogs` `userinfo` `serverinfo`",
        "🧹 Messages": "`clear [n]` `purge @user` `purgebot` `slowmode [s]`",
        "🔒 Channels": "`lock` `unlock` `lockdown` `hide` `unhide` `nuke`",
        "🏗️ Creation": "`channelcreate <n> [cat_id]` `deletechannel [#ch]` `rolecreate <n> [colour]`",
        "🚫 Filter": "`filter_add` `filter_remove` `filter_list`",
        "👥 Roles": "`role_add @user @role` `role_remove @user @role`",
        "🔔 Auto-Mod": "`antiinvite <enable/disable>`",
        "🎟️ Invites": "`invites [@user]` `i [@user]` · `invited [@user]` · `inviter [@user]` · `resetinvites @user` `ri @user` · `resetallinvites` `rai`",
        "🤖 Autoresponder": "`autoresponder <trigger> <msg>` `autoresponder_remove <trigger>` `autoresponder_list`",
        "🗑️ Autopurge": "`autopurge <#ch> <timer>` `autopurge_remove <#ch>` `autopurge_list` *(timer: 10m, 2h, 1d)*",
        "🛠️ Utility": "`ping` `announce` `poll` `report`",
    }
    for cat, val in cmds.items():
        e.add_field(name=cat, value=val, inline=False)
    await inter.response.send_message(embed=e, ephemeral=True)

# ══════════════════════════════════════════════════════════════════════════════
#  STICKY MESSAGES & STATUS
# ══════════════════════════════════════════════════════════════════════════════

async def _stickymessage(ctx_or_inter, channel: discord.TextChannel, message: str):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)
    config_col.update_one(
        {"guild_id": guild.id, "sticky_channel": channel.id},
        {"$set": {"sticky_text": message, "sticky_msg_id": None}},
        upsert=True
    )
    # Send the first sticky immediately
    sent = await channel.send(f"📌 {message}")
    config_col.update_one(
        {"guild_id": guild.id, "sticky_channel": channel.id},
        {"$set": {"sticky_msg_id": sent.id}}
    )
    await respond(ctx_or_inter, content=f"✅ Sticky message set in {channel.mention}.")

async def _stickyremove(ctx_or_inter, channel: discord.TextChannel):
    guild = get_guild(ctx_or_inter)
    doc = config_col.find_one({"guild_id": guild.id, "sticky_channel": channel.id})
    if not doc:
        return await respond(ctx_or_inter, content=f"❌ No sticky message found in {channel.mention}.", ephemeral=True)
    # Delete the last pinned bot message
    prev_id = doc.get("sticky_msg_id")
    if prev_id:
        try:
            prev = await channel.fetch_message(prev_id)
            await prev.delete()
        except Exception:
            pass
    config_col.delete_one({"guild_id": guild.id, "sticky_channel": channel.id})
    await respond(ctx_or_inter, content=f"✅ Sticky message removed from {channel.mention}.")

async def _setstatus(ctx_or_inter, status_type: str, *, message: str):
    guild = get_guild(ctx_or_inter)
    atype = {
        "playing": discord.ActivityType.playing,
        "watching": discord.ActivityType.watching,
        "listening": discord.ActivityType.listening,
        "competing": discord.ActivityType.competing,
    }.get(status_type.lower(), discord.ActivityType.playing)
    await bot.change_presence(activity=discord.Activity(type=atype, name=message))
    # Persist to MongoDB so it survives restarts
    set_config(guild.id, "bot_status", message)
    set_config(guild.id, "bot_status_type", status_type.lower())
    await respond(ctx_or_inter, content=f"✅ Bot status set to **{status_type.title()}** `{message}`.")

# ── Prefix commands ────────────────────────────────────────────────────────────

# ── Prefix commands ────────────────────────────────────────────────────────────

# ── Invite commands ────────────────────────────────────────────────────────────

@bot.command(name="invites", aliases=["i"])
async def cmd_invites(ctx, member: discord.Member = None):
    await _invites(ctx, member)

@bot.command(name="invited")
async def cmd_invited(ctx, member: discord.Member = None):
    await _invited(ctx, member)

@bot.command(name="inviter")
async def cmd_inviter(ctx, member: discord.Member = None):
    await _inviter(ctx, member)

@bot.command(name="resetinvites", aliases=["ri"])
async def cmd_resetinvites(ctx, member: discord.Member):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("❌ Admins only.")
    await _resetinvites(ctx, member)

@bot.command(name="resetallinvites", aliases=["rai"])
async def cmd_resetallinvites(ctx):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("❌ Admins only.")
    await _resetallinvites(ctx)

# ── Autoresponder commands ─────────────────────────────────────────────────────

@bot.command(name="autoresponder")
async def cmd_autoresponder(ctx, trigger: str, *, message: str):
    """!autoresponder <trigger> <message> — respond to trigger with message"""
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _autoresponder(ctx, trigger, message)

@bot.command(name="autoresponder_remove")
async def cmd_autoresponder_remove(ctx, trigger: str):
    """!autoresponder_remove <trigger> — remove an autoresponder"""
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _autoresponder_remove(ctx, trigger)

@bot.command(name="autoresponder_list")
async def cmd_autoresponder_list(ctx):
    """!autoresponder_list — list all autoresponders"""
    await _autoresponder_list(ctx)

@bot.command(name="autopurge")
async def cmd_autopurge(ctx, channel: discord.TextChannel, timer: str):
    """!autopurge <#channel> <timer> — auto-delete all messages in channel on a repeating schedule (e.g. 10m, 2h, 1d)"""
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _autopurge(ctx, channel, timer)

@bot.command(name="autopurge_remove")
async def cmd_autopurge_remove(ctx, channel: discord.TextChannel):
    """!autopurge_remove <#channel> — stop autopurge for a channel"""
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _autopurge_remove(ctx, channel)

@bot.command(name="autopurge_list")
async def cmd_autopurge_list(ctx):
    """!autopurge_list — list all autopurge schedules"""
    await _autopurge_list(ctx)

@bot.command()
async def stickymessage(ctx, channel: discord.TextChannel, *, message: str):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _stickymessage(ctx, channel, message)

@bot.command()
async def stickyremove(ctx, channel: discord.TextChannel):
    if not is_mod_check(ctx.author, ctx.guild.id):
        return await ctx.send("❌ You don't have permission.")
    await _stickyremove(ctx, channel)

@bot.command()
async def setstatus(ctx, status_type: str, *, message: str):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("❌ Admins only.")
    valid = ["playing", "watching", "listening", "competing"]
    if status_type.lower() not in valid:
        return await ctx.send(f"❌ Invalid type. Choose from: `{'` `'.join(valid)}`")
    await _setstatus(ctx, status_type, message=message)

# ── Slash commands ─────────────────────────────────────────────────────────────

@bot.tree.command(name="invites", description="Show invite stats for a user")
@app_commands.describe(member="The member to check (defaults to yourself)")
async def slash_invites(inter: discord.Interaction, member: discord.Member = None):
    await _invites(inter, member)

@bot.tree.command(name="invited", description="Show all users a person has invited (still in server)")
@app_commands.describe(member="The member to check (defaults to yourself)")
async def slash_invited(inter: discord.Interaction, member: discord.Member = None):
    await _invited(inter, member)

@bot.tree.command(name="inviter", description="Show who invited a user to the server")
@app_commands.describe(member="The member to check (defaults to yourself)")
async def slash_inviter(inter: discord.Interaction, member: discord.Member = None):
    await _inviter(inter, member)

@bot.tree.command(name="resetinvites", description="Reset invite stats for a user (Admin only)")
@app_commands.describe(member="The member whose invites to reset")
async def slash_resetinvites(inter: discord.Interaction, member: discord.Member):
    await _resetinvites(inter, member)

@bot.tree.command(name="resetallinvites", description="Reset ALL invite stats for the entire server (Admin only)")
async def slash_resetallinvites(inter: discord.Interaction):
    await _resetallinvites(inter)

@bot.tree.command(name="autoresponder", description="Set an autoresponder trigger and reply")
@app_commands.describe(trigger="The trigger word/phrase", message="The response message")
async def slash_autoresponder(inter: discord.Interaction, trigger: str, message: str):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _autoresponder(inter, trigger, message)

@bot.tree.command(name="autoresponder_remove", description="Remove an autoresponder by trigger")
@app_commands.describe(trigger="The trigger to remove")
async def slash_autoresponder_remove(inter: discord.Interaction, trigger: str):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _autoresponder_remove(inter, trigger)

@bot.tree.command(name="autoresponder_list", description="List all autoresponders in this server")
async def slash_autoresponder_list(inter: discord.Interaction):
    await _autoresponder_list(inter)

@bot.tree.command(name="autopurge", description="Auto-delete all messages in a channel on a repeating schedule")
@app_commands.describe(channel="The channel to autopurge", timer="Interval, e.g. 10m, 2h, 1d")
async def slash_autopurge(inter: discord.Interaction, channel: discord.TextChannel, timer: str):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _autopurge(inter, channel, timer)

@bot.tree.command(name="autopurge_remove", description="Stop autopurge for a channel")
@app_commands.describe(channel="The channel to stop autopurging")
async def slash_autopurge_remove(inter: discord.Interaction, channel: discord.TextChannel):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _autopurge_remove(inter, channel)

@bot.tree.command(name="autopurge_list", description="List all autopurge schedules in this server")
async def slash_autopurge_list(inter: discord.Interaction):
    await _autopurge_list(inter)

@bot.tree.command(name="stickymessage", description="Set a sticky message in a channel")
@app_commands.describe(channel="Target channel", message="The sticky message text")
async def slash_stickymessage(inter: discord.Interaction, channel: discord.TextChannel, message: str):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _stickymessage(inter, channel, message)

@bot.tree.command(name="stickyremove", description="Remove the sticky message from a channel")
@app_commands.describe(channel="The channel to remove sticky from")
async def slash_stickyremove(inter: discord.Interaction, channel: discord.TextChannel):
    if not mod_only(inter):
        return await inter.response.send_message("❌ You don't have permission.", ephemeral=True)
    await _stickyremove(inter, channel)

@bot.tree.command(name="setstatus", description="Set the bot's status (Admin only)")
@app_commands.describe(message="The status message")
@app_commands.choices(status_type=[
    app_commands.Choice(name="Playing", value="playing"),
    app_commands.Choice(name="Watching", value="watching"),
    app_commands.Choice(name="Listening", value="listening"),
    app_commands.Choice(name="Competing", value="competing"),
])
async def slash_setstatus(inter: discord.Interaction, status_type: str, message: str):
    if not admin_only(inter):
        return await inter.response.send_message("❌ Admins only.", ephemeral=True)
    await _setstatus(inter, status_type, message=message)

# ══════════════════════════════════════════════════════════════════════════════
#  DM ANNOUNCE / DM DELETE
# ══════════════════════════════════════════════════════════════════════════════

import uuid

async def _dmannounce(ctx_or_inter, text: str):
    guild = get_guild(ctx_or_inter)
    author = get_author(ctx_or_inter)

    # Defer immediately — this can take a while for large servers
    if isinstance(ctx_or_inter, discord.Interaction):
        await ctx_or_inter.response.defer(ephemeral=True)

    announce_id = str(uuid.uuid4())[:8].upper()   # e.g. "A3F9B1C2"
    sent_to = []
    failed = 0
    expire_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3)

    members = [m for m in guild.members if not m.bot]

    for member in members:
        try:
            msg = await member.send(
                f"📢 **Announcement from {guild.name}**\n\n{text}\n\n*Announcement ID: `{announce_id}`*"
            )
            sent_to.append({"user_id": member.id, "msg_id": msg.id})
        except Exception:
            failed += 1

    # Store in MongoDB with TTL expiry (3 days)
    dm_announces_col.insert_one({
        "announce_id": announce_id,
        "guild_id": guild.id,
        "author_id": author.id,
        "text": text,
        "sent_to": sent_to,
        "created_at": datetime.datetime.now(datetime.timezone.utc),
        "expire_at": expire_at,
    })

    e = discord.Embed(title="📢 DM Announcement Sent", color=discord.Color.green(),
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.add_field(name="Announcement ID", value=f"`{announce_id}`")
    e.add_field(name="Sent To", value=f"{len(sent_to)} members")
    e.add_field(name="Failed", value=str(failed))
    e.add_field(name="Expires (auto-delete ID)", value=f"<t:{int(expire_at.timestamp())}:R>")
    e.set_footer(text=f"Use /dmdelete {announce_id} to delete the DMs")

    if isinstance(ctx_or_inter, discord.Interaction):
        await ctx_or_inter.followup.send(embed=e, ephemeral=True)
    else:
        await ctx_or_inter.send(embed=e)

    await send_log(guild, e)


async def _dmdelete(ctx_or_inter, announce_id: str):
    guild = get_guild(ctx_or_inter)

    if isinstance(ctx_or_inter, discord.Interaction):
        await ctx_or_inter.response.defer(ephemeral=True)

    doc = dm_announces_col.find_one({
        "announce_id": announce_id.upper(),
        "guild_id": guild.id,
    })

    if not doc:
        msg = (
            f"❌ Announcement ID `{announce_id.upper()}` not found.\n"
            "It may have already been deleted or the 3-day auto-expiry has passed."
        )
        if isinstance(ctx_or_inter, discord.Interaction):
            return await ctx_or_inter.followup.send(msg, ephemeral=True)
        return await ctx_or_inter.send(msg)

    deleted = 0
    failed = 0

    for entry in doc.get("sent_to", []):
        try:
            user = bot.get_user(entry["user_id"]) or await bot.fetch_user(entry["user_id"])
            dm = await user.create_dm()
            msg = await dm.fetch_message(entry["msg_id"])
            await msg.delete()
            deleted += 1
        except Exception:
            failed += 1

    # Remove the record from MongoDB immediately after deletion
    dm_announces_col.delete_one({"announce_id": announce_id.upper(), "guild_id": guild.id})

    e = discord.Embed(title="🗑️ DM Announcement Deleted", color=discord.Color.red(),
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.add_field(name="Announcement ID", value=f"`{announce_id.upper()}`")
    e.add_field(name="Messages Deleted", value=str(deleted))
    e.add_field(name="Failed", value=str(failed))

    if isinstance(ctx_or_inter, discord.Interaction):
        await ctx_or_inter.followup.send(embed=e, ephemeral=True)
    else:
        await ctx_or_inter.send(embed=e)

    await send_log(guild, e)


# ── Prefix commands ────────────────────────────────────────────────────────────

@bot.command()
async def dmannounce(ctx, *, text: str):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("❌ Admins only.")
    await _dmannounce(ctx, text)

@bot.command()
async def dmdelete(ctx, announce_id: str):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("❌ Admins only.")
    await _dmdelete(ctx, announce_id)

# ── Slash commands ─────────────────────────────────────────────────────────────

@bot.tree.command(name="dmannounce", description="Send a DM to every member in the server (Admin only)")
@app_commands.describe(text="The message to send to all members")
async def slash_dmannounce(inter: discord.Interaction, text: str):
    if not admin_only(inter):
        return await inter.response.send_message("❌ Admins only.", ephemeral=True)
    await _dmannounce(inter, text)

@bot.tree.command(name="dmdelete", description="Delete a DM announcement by ID (Admin only)")
@app_commands.describe(announce_id="The announcement ID shown after /dmannounce")
async def slash_dmdelete(inter: discord.Interaction, announce_id: str):
    if not admin_only(inter):
        return await inter.response.send_message("❌ Admins only.", ephemeral=True)
    await _dmdelete(inter, announce_id)

# ══════════════════════════════════════════════════════════════════════════════
#  GLOBAL ERROR HANDLER
# ══════════════════════════════════════════════════════════════════════════════

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandInvokeError):
        error = error.original
    if isinstance(error, discord.Forbidden):
        return await ctx.send("🚫 **Missing Permissions** — check my role is high enough and I have the right permissions.")
    if isinstance(error, commands.MemberNotFound):
        return await ctx.send(f"❌ **Member Not Found:** `{error.argument}` — use @mention or user ID.")
    if isinstance(error, commands.UserNotFound):
        return await ctx.send(f"❌ **User Not Found:** `{error.argument}`")
    if isinstance(error, commands.RoleNotFound):
        return await ctx.send(f"❌ **Role Not Found:** `{error.argument}` — @mention the role.")
    if isinstance(error, commands.ChannelNotFound):
        return await ctx.send(f"❌ **Channel Not Found:** `{error.argument}` — #mention the channel.")
    if isinstance(error, commands.MissingRequiredArgument):
        return await ctx.send(f"⚠️ **Missing Argument:** `{error.param.name}` — run `!help {ctx.command}`")
    if isinstance(error, commands.BadArgument):
        return await ctx.send(f"⚠️ **Invalid Argument** — run `!help {ctx.command}`")
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, discord.HTTPException) and error.code == 50013:
        return await ctx.send("🚫 **Role Hierarchy Error** — drag my role above all member roles in Server Settings → Roles.")
    e = discord.Embed(title="💥 Unexpected Error", color=discord.Color.red(),
                      description=f"```{type(error).__name__}: {error}```")
    await ctx.send(embed=e)
    raise error

@bot.tree.error
async def on_slash_error(inter: discord.Interaction, error: app_commands.AppCommandError):
    msg = f"💥 Error: `{type(error).__name__}: {error}`"
    if inter.response.is_done():
        await inter.followup.send(msg, ephemeral=True)
    else:
        await inter.response.send_message(msg, ephemeral=True)

# ══════════════════════════════════════════════════════════════════════════════
#  RUN
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    TOKEN = os.getenv("DISCORD_TOKEN")
    if not TOKEN:
        raise ValueError("DISCORD_TOKEN environment variable not set.")
    bot.run(TOKEN)
