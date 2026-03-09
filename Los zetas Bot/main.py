import os
import re
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Literal

import aiosqlite
import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
PREFIX = os.getenv("PREFIX", "!")
DB_PATH = "bot.db"

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)

# -----------------------------
# Regex / Constants
# -----------------------------
INVITE_RE = re.compile(r"(discord\.gg/|discord\.com/invite/|discordapp\.com/invite/)\S+", re.IGNORECASE)
LINK_RE = re.compile(r"(https?://|www\.)\S+", re.IGNORECASE)

DEFAULT_AUTOMOD = {
    "antilink": 0,
    "antiinvite": 1,
    "badwords": 1,
    "caps": 1,
    "caps_percent": 70,
    "mention_limit": 6,
    "flood": 1,
    "flood_count": 6,
    "flood_seconds": 5,
    "action": "timeout",       # warn | timeout
    "timeout_minutes": 10,

    "raid_min_age_days": 3,    # hesap yaşı < X gün ise
    "raid_action": "timeout",  # none | timeout | kick
    "raid_timeout_minutes": 60,
}

# Runtime flood tracker (RAM)
_recent_msgs: dict[tuple[int, int], list[float]] = {}  # (guild_id, user_id) -> [timestamps]


def now_utc():
    return datetime.now(timezone.utc)


def iso_now():
    return now_utc().isoformat(timespec="seconds")


def truncate(s: str, n: int = 900) -> str:
    s = s or ""
    return s if len(s) <= n else s[: n - 3] + "..."


async def db_init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            guild_id INTEGER PRIMARY KEY,

            modlog_channel_id INTEGER,
            welcome_channel_id INTEGER,
            welcome_message TEXT,

            autorole_id INTEGER,

            tag TEXT,
            register_unregistered_role_id INTEGER,
            register_member_role_id INTEGER,

            ticket_category_id INTEGER,
            ticket_support_role_id INTEGER
        )
        """)

        await db.execute("""
        CREATE TABLE IF NOT EXISTS automod (
            guild_id INTEGER PRIMARY KEY,
            antilink INTEGER,
            antiinvite INTEGER,
            badwords INTEGER,
            caps INTEGER,
            caps_percent INTEGER,
            mention_limit INTEGER,
            flood INTEGER,
            flood_count INTEGER,
            flood_seconds INTEGER,
            action TEXT,
            timeout_minutes INTEGER,
            raid_min_age_days INTEGER,
            raid_action TEXT,
            raid_timeout_minutes INTEGER
        )
        """)

        await db.execute("""
        CREATE TABLE IF NOT EXISTS badwords (
            guild_id INTEGER NOT NULL,
            word TEXT NOT NULL,
            UNIQUE(guild_id, word)
        )
        """)

        await db.execute("""
        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            moderator_id INTEGER NOT NULL,
            reason TEXT,
            created_at TEXT NOT NULL
        )
        """)

        await db.execute("""
        CREATE TABLE IF NOT EXISTS cases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            case_no INTEGER NOT NULL,
            action TEXT NOT NULL,
            target_id INTEGER,
            moderator_id INTEGER,
            reason TEXT,
            duration_minutes INTEGER,
            created_at TEXT NOT NULL,
            UNIQUE(guild_id, case_no)
        )
        """)
        await db.commit()


async def ensure_guild_rows(guild_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        # settings row
        await db.execute("INSERT OR IGNORE INTO settings (guild_id) VALUES (?)", (guild_id,))
        # automod row
        await db.execute("""
        INSERT OR IGNORE INTO automod (
            guild_id, antilink, antiinvite, badwords, caps, caps_percent, mention_limit,
            flood, flood_count, flood_seconds, action, timeout_minutes,
            raid_min_age_days, raid_action, raid_timeout_minutes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            guild_id,
            DEFAULT_AUTOMOD["antilink"], DEFAULT_AUTOMOD["antiinvite"], DEFAULT_AUTOMOD["badwords"],
            DEFAULT_AUTOMOD["caps"], DEFAULT_AUTOMOD["caps_percent"], DEFAULT_AUTOMOD["mention_limit"],
            DEFAULT_AUTOMOD["flood"], DEFAULT_AUTOMOD["flood_count"], DEFAULT_AUTOMOD["flood_seconds"],
            DEFAULT_AUTOMOD["action"], DEFAULT_AUTOMOD["timeout_minutes"],
            DEFAULT_AUTOMOD["raid_min_age_days"], DEFAULT_AUTOMOD["raid_action"], DEFAULT_AUTOMOD["raid_timeout_minutes"],
        ))
        await db.commit()


async def get_setting(guild_id: int, key: str):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(f"SELECT {key} FROM settings WHERE guild_id=?", (guild_id,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def set_setting(guild_id: int, key: str, value):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE settings SET {key}=? WHERE guild_id=?", (value, guild_id))
        await db.commit()


async def get_automod(guild_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("""
        SELECT antilink, antiinvite, badwords, caps, caps_percent, mention_limit,
               flood, flood_count, flood_seconds, action, timeout_minutes,
               raid_min_age_days, raid_action, raid_timeout_minutes
        FROM automod WHERE guild_id=?
        """, (guild_id,)) as cur:
            row = await cur.fetchone()

    if not row:
        return DEFAULT_AUTOMOD.copy()

    keys = [
        "antilink", "antiinvite", "badwords", "caps", "caps_percent", "mention_limit",
        "flood", "flood_count", "flood_seconds", "action", "timeout_minutes",
        "raid_min_age_days", "raid_action", "raid_timeout_minutes"
    ]
    data = dict(zip(keys, row))
    return data


async def set_automod(guild_id: int, key: str, value):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE automod SET {key}=? WHERE guild_id=?", (value, guild_id))
        await db.commit()


async def get_modlog_channel(guild_id: int) -> Optional[int]:
    return await get_setting(guild_id, "modlog_channel_id")


async def send_modlog(guild: discord.Guild, embed: discord.Embed):
    ch_id = await get_modlog_channel(guild.id)
    if not ch_id:
        return
    ch = guild.get_channel(ch_id)
    if not ch:
        return
    try:
        await ch.send(embed=embed)
    except discord.Forbidden:
        pass


async def next_case_no(guild_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COALESCE(MAX(case_no), 0) + 1 FROM cases WHERE guild_id=?",
            (guild_id,)
        ) as cur:
            row = await cur.fetchone()
            return int(row[0])


async def create_case(
    guild_id: int,
    action: str,
    target_id: Optional[int],
    moderator_id: Optional[int],
    reason: str = "Belirtilmedi",
    duration_minutes: Optional[int] = None
) -> int:
    case_no = await next_case_no(guild_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        INSERT INTO cases (guild_id, case_no, action, target_id, moderator_id, reason, duration_minutes, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (guild_id, case_no, action, target_id, moderator_id, reason, duration_minutes, iso_now()))
        await db.commit()
    return case_no


async def add_warning(guild_id: int, user_id: int, moderator_id: int, reason: str) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        INSERT INTO warnings (guild_id, user_id, moderator_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?)
        """, (guild_id, user_id, moderator_id, reason, iso_now()))
        await db.commit()
        return cur.lastrowid


def is_caps_violation(text: str, percent_limit: int) -> bool:
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 10:
        return False
    upper = sum(1 for c in letters if c.isupper())
    pct = (upper / len(letters)) * 100
    return pct >= percent_limit


async def badword_list(guild_id: int) -> set[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT word FROM badwords WHERE guild_id=?", (guild_id,)) as cur:
            rows = await cur.fetchall()
    return {r[0] for r in rows}


# -----------------------------
# Events
# -----------------------------
@bot.event
async def on_ready():
    await db_init()
    for g in bot.guilds:
        await ensure_guild_rows(g.id)
    print(f"Logged in as {bot.user} | prefix={PREFIX}")


@bot.event
async def on_guild_join(guild: discord.Guild):
    await ensure_guild_rows(guild.id)


@bot.event
async def on_member_join(member: discord.Member):
    await ensure_guild_rows(member.guild.id)
    am = await get_automod(member.guild.id)

    # Anti-raid: account age
    if member.created_at:
        age_days = (now_utc() - member.created_at.replace(tzinfo=timezone.utc)).days
    else:
        age_days = 999

    raid_min = int(am["raid_min_age_days"] or 0)
    raid_action = (am["raid_action"] or "none").lower()
    raid_to = int(am["raid_timeout_minutes"] or 0)

    if raid_min > 0 and age_days < raid_min and raid_action != "none":
        reason = f"Anti-raid: Hesap yaşı {age_days} gün (< {raid_min})"
        if raid_action == "kick":
            try:
                await member.kick(reason=reason)
                case_no = await create_case(member.guild.id, "ANTI-RAID KICK", member.id, bot.user.id, reason)
                e = discord.Embed(title="Anti-Raid", color=discord.Color.red(), timestamp=now_utc())
                e.description = f"Üye kicklendi.\nCase: `#{case_no}`"
                e.add_field(name="Üye", value=f"{member} (`{member.id}`)", inline=False)
                e.add_field(name="Sebep", value=reason, inline=False)
                await send_modlog(member.guild, e)
                return
            except discord.Forbidden:
                pass

        if raid_action == "timeout":
            try:
                until = now_utc() + timedelta(minutes=raid_to if raid_to > 0 else 60)
                await member.timeout(until, reason=reason)
                case_no = await create_case(member.guild.id, "ANTI-RAID TIMEOUT", member.id, bot.user.id, reason, raid_to)
                e = discord.Embed(title="Anti-Raid", color=discord.Color.orange(), timestamp=now_utc())
                e.description = f"Üye timeout yedi.\nCase: `#{case_no}`"
                e.add_field(name="Üye", value=f"{member} (`{member.id}`)", inline=False)
                e.add_field(name="Süre", value=f"{raid_to} dk", inline=False)
                e.add_field(name="Sebep", value=reason, inline=False)
                await send_modlog(member.guild, e)
            except discord.Forbidden:
                pass

    # Autorole
    autorole_id = await get_setting(member.guild.id, "autorole_id")
    if autorole_id:
        role = member.guild.get_role(int(autorole_id))
        if role:
            try:
                await member.add_roles(role, reason="Autorole")
            except discord.Forbidden:
                pass

    # Welcome
    welcome_ch_id = await get_setting(member.guild.id, "welcome_channel_id")
    if welcome_ch_id:
        ch = member.guild.get_channel(int(welcome_ch_id))
        if ch:
            msg = await get_setting(member.guild.id, "welcome_message")
            if not msg:
                msg = "Hoş geldin {user} — {server}!"
            msg = msg.replace("{user}", member.mention).replace("{server}", member.guild.name)
            try:
                await ch.send(msg)
            except discord.Forbidden:
                pass


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    await ensure_guild_rows(message.guild.id)
    am = await get_automod(message.guild.id)

    # AutoMod bypass: yönetici / modlar için istersen burada ayrı kontrol koyabilirsin.
    # Şimdilik: manage_messages olanlara dokunma
    if isinstance(message.author, discord.Member) and message.author.guild_permissions.manage_messages:
        await bot.process_commands(message)
        return

    content = message.content or ""
    violated_reason = None
    delete_it = False

    # Anti-invite
    if int(am["antiinvite"]) == 1 and INVITE_RE.search(content):
        violated_reason = "Davet linki (invite) yasak."
        delete_it = True

    # Anti-link
    if not violated_reason and int(am["antilink"]) == 1 and LINK_RE.search(content):
        violated_reason = "Link paylaşımı yasak."
        delete_it = True

    # Badwords
    if not violated_reason and int(am["badwords"]) == 1 and content:
        words = await badword_list(message.guild.id)
        lowered = content.casefold()
        for w in words:
            if w and w.casefold() in lowered:
                violated_reason = f"Kötü kelime filtresi: `{w}`"
                delete_it = True
                break

    # Caps
    if not violated_reason and int(am["caps"]) == 1 and content:
        if is_caps_violation(content, int(am["caps_percent"] or 70)):
            violated_reason = f"Aşırı CAPS (limit %{am['caps_percent']})."
            delete_it = False  # istersen True yapabilirsin

    # Mention spam
    if not violated_reason and int(am["mention_limit"] or 0) > 0:
        mention_count = len(message.mentions) + len(message.role_mentions)
        if mention_count >= int(am["mention_limit"]):
            violated_reason = f"Mention spam (limit {am['mention_limit']})."
            delete_it = True

    # Flood
    if not violated_reason and int(am["flood"]) == 1:
        key = (message.guild.id, message.author.id)
        ts = message.created_at.replace(tzinfo=timezone.utc).timestamp()
        window_s = int(am["flood_seconds"] or 5)
        count = int(am["flood_count"] or 6)

        arr = _recent_msgs.get(key, [])
        arr = [x for x in arr if ts - x <= window_s]
        arr.append(ts)
        _recent_msgs[key] = arr
        if len(arr) >= count:
            violated_reason = f"Flood (son {window_s} sn içinde {len(arr)} mesaj)."
            delete_it = True

    if violated_reason:
        # Delete message
        if delete_it:
            try:
                await message.delete()
            except discord.Forbidden:
                pass

        action = (am["action"] or "timeout").lower()
        to_min = int(am["timeout_minutes"] or 10)

        member: discord.Member = message.author  # type: ignore

        # Auto action: warn veya timeout
        if action == "warn":
            warn_id = await add_warning(message.guild.id, member.id, bot.user.id, f"[AUTOMOD] {violated_reason}")
            case_no = await create_case(message.guild.id, "AUTOMOD WARN", member.id, bot.user.id, violated_reason)
            try:
                await message.channel.send(
                    f"{member.mention} uyarı: **{violated_reason}** (WarnID `{warn_id}`, Case `#{case_no}`)",
                    delete_after=6
                )
            except discord.Forbidden:
                pass

        else:  # timeout
            try:
                until = now_utc() + timedelta(minutes=to_min)
                await member.timeout(until, reason=f"AutoMod: {violated_reason}")
                case_no = await create_case(message.guild.id, "AUTOMOD TIMEOUT", member.id, bot.user.id, violated_reason, to_min)

                e = discord.Embed(title="AutoMod Timeout", color=discord.Color.red(), timestamp=now_utc())
                e.add_field(name="Üye", value=f"{member} (`{member.id}`)", inline=False)
                e.add_field(name="Kanal", value=message.channel.mention, inline=False)
                e.add_field(name="Süre", value=f"{to_min} dk", inline=False)
                e.add_field(name="Sebep", value=violated_reason, inline=False)
                e.add_field(name="Case", value=f"#{case_no}", inline=False)
                await send_modlog(message.guild, e)
            except discord.Forbidden:
                pass

        return  # ihlal yakalandı -> komut işlemeyelim

    await bot.process_commands(message)


@bot.event
async def on_message_delete(message: discord.Message):
    if not message.guild or message.author.bot:
        return
    ch_id = await get_modlog_channel(message.guild.id)
    if not ch_id:
        return

    e = discord.Embed(title="Mesaj Silindi", color=discord.Color.dark_orange(), timestamp=now_utc())
    e.add_field(name="Yazan", value=f"{message.author} (`{message.author.id}`)", inline=False)
    e.add_field(name="Kanal", value=message.channel.mention, inline=False)
    if message.content:
        e.add_field(name="İçerik", value=truncate(message.content), inline=False)
    await send_modlog(message.guild, e)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if not after.guild or after.author.bot:
        return
    if before.content == after.content:
        return
    ch_id = await get_modlog_channel(after.guild.id)
    if not ch_id:
        return

    e = discord.Embed(title="Mesaj Düzenlendi", color=discord.Color.blurple(), timestamp=now_utc())
    e.add_field(name="Yazan", value=f"{after.author} (`{after.author.id}`)", inline=False)
    e.add_field(name="Kanal", value=after.channel.mention, inline=False)
    e.add_field(name="Önce", value=truncate(before.content), inline=False)
    e.add_field(name="Sonra", value=truncate(after.content), inline=False)
    await send_modlog(after.guild, e)

# -----------------------------
# HELP
# -----------------------------
@bot.command(name="help")
async def help_cmd(ctx: commands.Context):
    e = discord.Embed(title="LosZetas Bot Komutları", color=discord.Color.blurple())
    e.description = f"Prefix: `{PREFIX}`"

    e.add_field(name="Kurulum", value=(
        f"`{PREFIX}setmodlog #kanal`\n"
        f"`{PREFIX}setwelcome #kanal`\n"
        f"`{PREFIX}welcomemsg <mesaj>` ( {`{user}`} {`{server}`} )\n"
        f"`{PREFIX}setautorole @rol`\n"
        f"`{PREFIX}settag <tag>`\n"
        f"`{PREFIX}setregister unregistered @rol`\n"
        f"`{PREFIX}setregister member @rol`\n"
        f"`{PREFIX}setticket category #kategori`\n"
        f"`{PREFIX}setticket support @rol`"
    ), inline=False)

    e.add_field(name="Moderasyon", value=(
        f"`{PREFIX}warn @üye [sebep]` / `{PREFIX}warnings @üye` / `{PREFIX}unwarn <id>`\n"
        f"`{PREFIX}timeout @üye <dk> [sebep]` / `{PREFIX}untimeout @üye`\n"
        f"`{PREFIX}kick @üye [sebep]` / `{PREFIX}ban @üye [sebep]` / `{PREFIX}unban <user_id>`\n"
        f"`{PREFIX}clear <1-200>` / `{PREFIX}lock [#kanal]` / `{PREFIX}unlock [#kanal]`\n"
        f"`{PREFIX}slowmode <sn>`\n"
        f"`{PREFIX}çek @üye` (ses kanalına çek)"
    ), inline=False)

    e.add_field(name="AutoMod", value=(
        f"`{PREFIX}automod` (durum)\n"
        f"`{PREFIX}automod antilink on/off`\n"
        f"`{PREFIX}automod antiinvite on/off`\n"
        f"`{PREFIX}automod caps on/off` + `{PREFIX}automod capslimit 70`\n"
        f"`{PREFIX}automod mentionlimit 6`\n"
        f"`{PREFIX}automod action warn|timeout [dk]`\n"
        f"`{PREFIX}badword add <kelime>` / `remove <kelime>` / `list`"
    ), inline=False)

    e.add_field(name="Kayıt/Ticket", value=(
        f"`{PREFIX}kayıt @üye isim yaş`\n"
        f"`{PREFIX}ticket [sebep]` / `{PREFIX}ticketclose`"
    ), inline=False)

    await ctx.reply(embed=e, mention_author=False)

# -----------------------------
# Setup commands
# -----------------------------
@bot.command(name="setmodlog")
@commands.has_permissions(administrator=True)
async def setmodlog_cmd(ctx: commands.Context, channel: discord.TextChannel):
    await ensure_guild_rows(ctx.guild.id)
    await set_setting(ctx.guild.id, "modlog_channel_id", channel.id)
    await ctx.reply(f"Mod-log ayarlandı: {channel.mention}", mention_author=False)

@bot.command(name="setwelcome")
@commands.has_permissions(administrator=True)
async def setwelcome_cmd(ctx: commands.Context, channel: discord.TextChannel):
    await ensure_guild_rows(ctx.guild.id)
    await set_setting(ctx.guild.id, "welcome_channel_id", channel.id)
    await ctx.reply(f"Welcome kanalı: {channel.mention}", mention_author=False)

@bot.command(name="welcomemsg")
@commands.has_permissions(administrator=True)
async def welcomemsg_cmd(ctx: commands.Context, *, msg: str):
    await ensure_guild_rows(ctx.guild.id)
    await set_setting(ctx.guild.id, "welcome_message", msg)
    await ctx.reply("Welcome mesajı ayarlandı.", mention_author=False)

@bot.command(name="setautorole")
@commands.has_permissions(administrator=True)
async def setautorole_cmd(ctx: commands.Context, role: discord.Role):
    await ensure_guild_rows(ctx.guild.id)
    await set_setting(ctx.guild.id, "autorole_id", role.id)
    await ctx.reply(f"Autorole ayarlandı: {role.mention}", mention_author=False)

@bot.command(name="settag")
@commands.has_permissions(administrator=True)
async def settag_cmd(ctx: commands.Context, *, tag: str):
    await ensure_guild_rows(ctx.guild.id)
    await set_setting(ctx.guild.id, "tag", tag.strip())
    await ctx.reply(f"Tag ayarlandı: `{tag.strip()}`", mention_author=False)

@bot.command(name="setregister")
@commands.has_permissions(administrator=True)
async def setregister_cmd(ctx: commands.Context, which: str, role: discord.Role):
    await ensure_guild_rows(ctx.guild.id)
    which = which.lower()
    if which == "unregistered":
        await set_setting(ctx.guild.id, "register_unregistered_role_id", role.id)
        await ctx.reply(f"Kayıtsız rol: {role.mention}", mention_author=False)
    elif which == "member":
        await set_setting(ctx.guild.id, "register_member_role_id", role.id)
        await ctx.reply(f"Üye rol: {role.mention}", mention_author=False)
    else:
        await ctx.reply("Kullanım: `!setregister unregistered @rol` veya `!setregister member @rol`", mention_author=False)

@bot.command(name="setticket")
@commands.has_permissions(administrator=True)
async def setticket_cmd(ctx: commands.Context, which: str, target):
    await ensure_guild_rows(ctx.guild.id)
    which = which.lower()
    if which == "category":
        if not isinstance(target, discord.CategoryChannel):
            await ctx.reply("Kategori etiketle: `!setticket category #Kategori`", mention_author=False)
            return
        await set_setting(ctx.guild.id, "ticket_category_id", target.id)
        await ctx.reply(f"Ticket kategorisi: `{target.name}`", mention_author=False)
    elif which == "support":
        if not isinstance(target, discord.Role):
            await ctx.reply("Destek rolü: `!setticket support @rol`", mention_author=False)
            return
        await set_setting(ctx.guild.id, "ticket_support_role_id", target.id)
        await ctx.reply(f"Ticket support rolü: {target.mention}", mention_author=False)
    else:
        await ctx.reply("Kullanım: `!setticket category #Kategori` / `!setticket support @rol`", mention_author=False)

# Converter trick: discord.py otomatik çevirmesi için overload
@setticket_cmd.error
async def setticket_err(ctx: commands.Context, error):
    # Kullanıcı #kategori yazınca bazen TextChannel gibi algılanabilir; bu yüzden basit mesaj
    if isinstance(error, commands.BadArgument):
        await ctx.reply("Kullanım: `!setticket category #Kategori` veya `!setticket support @rol`", mention_author=False)
    else:
        raise error

# -----------------------------
# AutoMod config
# -----------------------------
@bot.group(name="automod", invoke_without_command=True)
@commands.has_permissions(administrator=True)
async def automod_group(ctx: commands.Context):
    await ensure_guild_rows(ctx.guild.id)
    am = await get_automod(ctx.guild.id)
    e = discord.Embed(title="AutoMod Durum", color=discord.Color.teal())
    for k in ["antilink", "antiinvite", "badwords", "caps", "caps_percent", "mention_limit",
              "flood", "flood_count", "flood_seconds", "action", "timeout_minutes",
              "raid_min_age_days", "raid_action", "raid_timeout_minutes"]:
        e.add_field(name=k, value=str(am[k]), inline=True)
    await ctx.reply(embed=e, mention_author=False)

@automod_group.command(name="antilink")
@commands.has_permissions(administrator=True)
async def automod_antilink(ctx: commands.Context, value: str):
    await set_automod(ctx.guild.id, "antilink", 1 if value.lower() == "on" else 0)
    await ctx.reply("antilink güncellendi.", mention_author=False)

@automod_group.command(name="antiinvite")
@commands.has_permissions(administrator=True)
async def automod_antiinvite(ctx: commands.Context, value: str):
    await set_automod(ctx.guild.id, "antiinvite", 1 if value.lower() == "on" else 0)
    await ctx.reply("antiinvite güncellendi.", mention_author=False)

@automod_group.command(name="badwords")
@commands.has_permissions(administrator=True)
async def automod_badwords(ctx: commands.Context, value: str):
    await set_automod(ctx.guild.id, "badwords", 1 if value.lower() == "on" else 0)
    await ctx.reply("badwords güncellendi.", mention_author=False)

@automod_group.command(name="caps")
@commands.has_permissions(administrator=True)
async def automod_caps(ctx: commands.Context, value: str):
    await set_automod(ctx.guild.id, "caps", 1 if value.lower() == "on" else 0)
    await ctx.reply("caps güncellendi.", mention_author=False)

@automod_group.command(name="capslimit")
@commands.has_permissions(administrator=True)
async def automod_capslimit(ctx: commands.Context, percent: int):
    percent = max(10, min(100, percent))
    await set_automod(ctx.guild.id, "caps_percent", percent)
    await ctx.reply(f"caps_percent = {percent}", mention_author=False)

@automod_group.command(name="mentionlimit")
@commands.has_permissions(administrator=True)
async def automod_mentionlimit(ctx: commands.Context, limit: int):
    limit = max(0, min(50, limit))
    await set_automod(ctx.guild.id, "mention_limit", limit)
    await ctx.reply(f"mention_limit = {limit}", mention_author=False)

@automod_group.command(name="action")
@commands.has_permissions(administrator=True)
async def automod_action(ctx: commands.Context, action: str, minutes: int = 10):
    action = action.lower()
    if action not in ("warn", "timeout"):
        await ctx.reply("action: `warn` veya `timeout`", mention_author=False)
        return
    await set_automod(ctx.guild.id, "action", action)
    if action == "timeout":
        minutes = max(1, min(40320, minutes))
        await set_automod(ctx.guild.id, "timeout_minutes", minutes)
        await ctx.reply(f"AutoMod action=timeout ({minutes} dk)", mention_author=False)
    else:
        await ctx.reply("AutoMod action=warn", mention_author=False)

# -----------------------------
# Badwords 관리
# -----------------------------
@bot.group(name="badword", invoke_without_command=True)
@commands.has_permissions(administrator=True)
async def badword_group(ctx: commands.Context):
    await ctx.reply("Kullanım: `!badword add <kelime>` / `remove <kelime>` / `list`", mention_author=False)

@badword_group.command(name="add")
@commands.has_permissions(administrator=True)
async def badword_add(ctx: commands.Context, *, word: str):
    word = word.strip()
    if not word:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO badwords (guild_id, word) VALUES (?, ?)", (ctx.guild.id, word))
        await db.commit()
    await ctx.reply(f"Eklendi: `{word}`", mention_author=False)

@badword_group.command(name="remove")
@commands.has_permissions(administrator=True)
async def badword_remove(ctx: commands.Context, *, word: str):
    word = word.strip()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM badwords WHERE guild_id=? AND word=?", (ctx.guild.id, word))
        await db.commit()
    await ctx.reply(f"Silindi: `{word}`", mention_author=False)

@badword_group.command(name="list")
@commands.has_permissions(administrator=True)
async def badword_list_cmd(ctx: commands.Context):
    words = sorted(list(await badword_list(ctx.guild.id)))
    if not words:
        await ctx.reply("Liste boş.", mention_author=False)
        return
    await ctx.reply("Badwords:\n" + ", ".join(f"`{w}`" for w in words[:80]), mention_author=False)

# -----------------------------
# Moderasyon komutları
# -----------------------------
@bot.command(name="warn")
@commands.has_permissions(moderate_members=True)
async def warn_cmd(ctx: commands.Context, member: discord.Member, *, reason: str = "Belirtilmedi"):
    warn_id = await add_warning(ctx.guild.id, member.id, ctx.author.id, reason)
    case_no = await create_case(ctx.guild.id, "WARN", member.id, ctx.author.id, reason)

    e = discord.Embed(title="Warn", color=discord.Color.orange(), timestamp=now_utc())
    e.add_field(name="Üye", value=f"{member} (`{member.id}`)", inline=False)
    e.add_field(name="Mod", value=f"{ctx.author} (`{ctx.author.id}`)", inline=False)
    e.add_field(name="Sebep", value=reason, inline=False)
    e.add_field(name="WarnID", value=str(warn_id), inline=True)
    e.add_field(name="Case", value=f"#{case_no}", inline=True)

    await ctx.reply(f"{member.mention} uyarıldı. (WarnID `{warn_id}`, Case `#{case_no}`)", mention_author=False)
    await send_modlog(ctx.guild, e)

@bot.command(name="warnings")
@commands.has_permissions(moderate_members=True)
async def warnings_cmd(ctx: commands.Context, member: discord.Member):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("""
        SELECT id, moderator_id, reason, created_at
        FROM warnings WHERE guild_id=? AND user_id=?
        ORDER BY id DESC LIMIT 10
        """, (ctx.guild.id, member.id)) as cur:
            rows = await cur.fetchall()

    e = discord.Embed(title=f"Warnings: {member}", color=discord.Color.gold())
    if not rows:
        e.description = "Uyarı yok."
        await ctx.reply(embed=e, mention_author=False)
        return

    text = []
    for wid, mod_id, reason, created_at in rows:
        text.append(f"• `#{wid}` | <@{mod_id}> | `{created_at}`\n  {reason}")
    e.add_field(name="Son 10", value=truncate("\n".join(text), 1024), inline=False)
    await ctx.reply(embed=e, mention_author=False)

@bot.command(name="unwarn")
@commands.has_permissions(moderate_members=True)
async def unwarn_cmd(ctx: commands.Context, warn_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT user_id, reason FROM warnings WHERE id=? AND guild_id=?", (warn_id, ctx.guild.id)) as cur:
            row = await cur.fetchone()
        if not row:
            await ctx.reply("Uyarı bulunamadı.", mention_author=False)
            return
        await db.execute("DELETE FROM warnings WHERE id=? AND guild_id=?", (warn_id, ctx.guild.id))
        await db.commit()

    case_no = await create_case(ctx.guild.id, "UNWARN", int(row[0]), ctx.author.id, f"WarnID {warn_id} silindi")
    await ctx.reply(f"Warn silindi: `{warn_id}` (Case `#{case_no}`)", mention_author=False)

@bot.command(name="timeout")
@commands.has_permissions(moderate_members=True)
async def timeout_cmd(ctx: commands.Context, member: discord.Member, minutes: int, *, reason: str = "Belirtilmedi"):
    minutes = max(1, min(40320, minutes))
    until = now_utc() + timedelta(minutes=minutes)
    await member.timeout(until, reason=reason)
    case_no = await create_case(ctx.guild.id, "TIMEOUT", member.id, ctx.author.id, reason, minutes)

    e = discord.Embed(title="Timeout", color=discord.Color.red(), timestamp=now_utc())
    e.add_field(name="Üye", value=f"{member} (`{member.id}`)", inline=False)
    e.add_field(name="Süre", value=f"{minutes} dk", inline=False)
    e.add_field(name="Sebep", value=reason, inline=False)
    e.add_field(name="Mod", value=f"{ctx.author} (`{ctx.author.id}`)", inline=False)
    e.add_field(name="Case", value=f"#{case_no}", inline=False)

    await ctx.reply(f"{member.mention} timeout: **{minutes}dk** (Case `#{case_no}`)", mention_author=False)
    await send_modlog(ctx.guild, e)

@bot.command(name="untimeout")
@commands.has_permissions(moderate_members=True)
async def untimeout_cmd(ctx: commands.Context, member: discord.Member):
    await member.timeout(None, reason=f"Timeout kaldırıldı: {ctx.author}")
    case_no = await create_case(ctx.guild.id, "UNTIMEOUT", member.id, ctx.author.id, "Timeout kaldırıldı")
    await ctx.reply(f"{member.mention} timeout kaldırıldı. (Case `#{case_no}`)", mention_author=False)

@bot.command(name="kick")
@commands.has_permissions(kick_members=True)
async def kick_cmd(ctx: commands.Context, member: discord.Member, *, reason: str = "Belirtilmedi"):
    await member.kick(reason=reason)
    case_no = await create_case(ctx.guild.id, "KICK", member.id, ctx.author.id, reason)
    await ctx.reply(f"{member} kicklendi. (Case `#{case_no}`)", mention_author=False)

@bot.command(name="ban")
@commands.has_permissions(ban_members=True)
async def ban_cmd(ctx: commands.Context, member: discord.Member, *, reason: str = "Belirtilmedi"):
    await member.ban(reason=reason, delete_message_days=1)
    case_no = await create_case(ctx.guild.id, "BAN", member.id, ctx.author.id, reason)
    await ctx.reply(f"{member} banlandı. (Case `#{case_no}`)", mention_author=False)

@bot.command(name="unban")
@commands.has_permissions(ban_members=True)
async def unban_cmd(ctx: commands.Context, user_id: int, *, reason: str = "Belirtilmedi"):
    await ctx.guild.unban(discord.Object(id=user_id), reason=reason)
    case_no = await create_case(ctx.guild.id, "UNBAN", user_id, ctx.author.id, reason)
    await ctx.reply(f"`{user_id}` ban açıldı. (Case `#{case_no}`)", mention_author=False)

@bot.command(name="clear", aliases=["purge", "sil"])
@commands.has_permissions(manage_messages=True)
async def clear_cmd(ctx: commands.Context, amount: int):
    amount = max(1, min(200, amount))
    deleted = await ctx.channel.purge(limit=amount + 1)
    await ctx.send(f"{len(deleted)-1} mesaj silindi.", delete_after=3)

@bot.command(name="lock", aliases=["kilit"])
@commands.has_permissions(manage_channels=True)
async def lock_cmd(ctx: commands.Context, channel: discord.TextChannel | None = None):
    channel = channel or ctx.channel
    ow = channel.overwrites_for(ctx.guild.default_role)
    ow.send_messages = False
    await channel.set_permissions(ctx.guild.default_role, overwrite=ow, reason=f"Lock by {ctx.author}")
    await ctx.reply(f"{channel.mention} kilitlendi.", mention_author=False)

@bot.command(name="unlock", aliases=["kilitaç", "kilitac"])
@commands.has_permissions(manage_channels=True)
async def unlock_cmd(ctx: commands.Context, channel: discord.TextChannel | None = None):
    channel = channel or ctx.channel
    ow = channel.overwrites_for(ctx.guild.default_role)
    ow.send_messages = None
    await channel.set_permissions(ctx.guild.default_role, overwrite=ow, reason=f"Unlock by {ctx.author}")
    await ctx.reply(f"{channel.mention} kilidi açıldı.", mention_author=False)

@bot.command(name="slowmode", aliases=["yavaşmod", "yavasmod"])
@commands.has_permissions(manage_channels=True)
async def slowmode_cmd(ctx: commands.Context, seconds: int):
    seconds = max(0, min(21600, seconds))
    await ctx.channel.edit(slowmode_delay=seconds, reason=f"Slowmode by {ctx.author}")
    await ctx.reply(f"Slowmode: `{seconds}` sn", mention_author=False)

@bot.command(name="çek", aliases=["cek"])
@commands.has_permissions(move_members=True)
async def cek_cmd(ctx: commands.Context, member: discord.Member):
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.reply("Önce bir ses kanalına gir.", mention_author=False)
        return
    if not member.voice or not member.voice.channel:
        await ctx.reply("Hedef üye ses kanalında değil.", mention_author=False)
        return
    await member.move_to(ctx.author.voice.channel, reason=f"Voice pull by {ctx.author}")
    await ctx.reply(f"{member.mention} kanala çekildi.", mention_author=False)

# -----------------------------
# Kayıt sistemi
# -----------------------------
@bot.command(name="kayıt", aliases=["kayit", "register"])
@commands.has_permissions(manage_nicknames=True)
async def kayit_cmd(ctx: commands.Context, member: discord.Member, name: str, age: str):
    await ensure_guild_rows(ctx.guild.id)
    tag = await get_setting(ctx.guild.id, "tag") or ""
    unreg_id = await get_setting(ctx.guild.id, "register_unregistered_role_id")
    mem_id = await get_setting(ctx.guild.id, "register_member_role_id")

    if not mem_id:
        await ctx.reply("Önce üye rolünü ayarla: `!setregister member @rol`", mention_author=False)
        return

    nick = f"{tag} {name} | {age}".strip()
    try:
        await member.edit(nick=nick, reason=f"Kayıt: {ctx.author}")
    except discord.Forbidden:
        pass

    roles_to_add = []
    mem_role = ctx.guild.get_role(int(mem_id))
    if mem_role:
        roles_to_add.append(mem_role)

    try:
        if roles_to_add:
            await member.add_roles(*roles_to_add, reason=f"Kayıt: {ctx.author}")
        if unreg_id:
            unreg_role = ctx.guild.get_role(int(unreg_id))
            if unreg_role:
                await member.remove_roles(unreg_role, reason=f"Kayıt: {ctx.author}")
    except discord.Forbidden:
        await ctx.reply("Rol düzenlemek için bot rolünü yukarı al ve izinleri kontrol et.", mention_author=False)
        return

    case_no = await create_case(ctx.guild.id, "REGISTER", member.id, ctx.author.id, f"{name} | {age}")
    await ctx.reply(f"{member.mention} kaydedildi. (Case `#{case_no}`)", mention_author=False)

# -----------------------------
# Ticket sistemi
# -----------------------------
@bot.command(name="ticket")
@commands.cooldown(1, 30, commands.BucketType.user)
async def ticket_cmd(ctx: commands.Context, *, reason: str = "Belirtilmedi"):
    await ensure_guild_rows(ctx.guild.id)
    cat_id = await get_setting(ctx.guild.id, "ticket_category_id")
    sup_id = await get_setting(ctx.guild.id, "ticket_support_role_id")

    if not cat_id or not sup_id:
        await ctx.reply("Ticket için önce ayarla: `!setticket category #Kategori` ve `!setticket support @rol`", mention_author=False)
        return

    category = ctx.guild.get_channel(int(cat_id))
    support_role = ctx.guild.get_role(int(sup_id))
    if not isinstance(category, discord.CategoryChannel) or not support_role:
        await ctx.reply("Ticket ayarları geçersiz. Tekrar ayarla.", mention_author=False)
        return

    name = f"ticket-{ctx.author.name}".lower()
    overwrites = {
        ctx.guild.default_role: discord.PermissionOverwrite(view_channel=False),
        ctx.author: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        support_role: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        ctx.guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, read_message_history=True),
    }

    channel = await ctx.guild.create_text_channel(
        name=name,
        category=category,
        overwrites=overwrites,
        reason=f"Ticket by {ctx.author}"
    )

    e = discord.Embed(title="Ticket Açıldı", color=discord.Color.green(), timestamp=now_utc())
    e.add_field(name="Açan", value=ctx.author.mention, inline=False)
    e.add_field(name="Sebep", value=reason, inline=False)
    e.set_footer(text=f"Kapatmak için: {PREFIX}ticketclose")
    await channel.send(content=f"{ctx.author.mention} {support_role.mention}", embed=e)
    await ctx.reply(f"Ticket oluşturuldu: {channel.mention}", mention_author=False)

@bot.command(name="ticketclose")
@commands.has_permissions(manage_channels=True)
async def ticketclose_cmd(ctx: commands.Context):
    if not isinstance(ctx.channel, discord.TextChannel) or not ctx.channel.name.startswith("ticket-"):
        await ctx.reply("Bu kanal bir ticket değil.", mention_author=False)
        return
    await ctx.reply("Ticket 5 saniye sonra kapatılıyor...", mention_author=False)
    await asyncio.sleep(5)
    await ctx.channel.delete(reason=f"Ticket closed by {ctx.author}")

# -----------------------------
# Error handling
# -----------------------------
@bot.event
async def on_command_error(ctx: commands.Context, error: Exception):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        await ctx.reply("Bu komut için yetkin yok.", mention_author=False)
        return
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.reply(f"Eksik argüman. `{PREFIX}help`", mention_author=False)
        return
    if isinstance(error, commands.BadArgument):
        await ctx.reply(f"Hatalı argüman. `{PREFIX}help`", mention_author=False)
        return
    if isinstance(error, commands.CommandOnCooldown):
        await ctx.reply(f"Cooldown: {error.retry_after:.0f} sn bekle.", mention_author=False)
        return

    await ctx.reply(f"Hata: `{type(error).__name__}`", mention_author=False)
    raise error

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN yok (.env).")

bot.run(TOKEN)