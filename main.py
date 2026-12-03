import asyncio
import math
import os
import random
import re
import sqlite3
import tempfile
import time
import traceback

import discord
from discord.ext import commands, tasks

# ====================== config ======================
PREFIX = ","
OWNER_ID = 402746365089677322                    # Discord user ID of the bot owner
DB_PATH = os.getenv("DB_PATH", "currency.db")    # a Railway volume path also works (see notes)
DEFAULT_CURRENCY = "sob"
PER_PAGE = 10
VIEW_TIMEOUT = 120
START_TIME = time.time()
BOT_VERSION = "v8"                               # shown in ,ping / ,help / startup log
DEFAULT_SOB_EMOJI = os.getenv("SOB_EMOJI", "😭")  # earns sob even before ,sob set

# automatic backups: the bot stores its database in a private Discord channel and
# restores it on start, so redeploys no longer wipe balances / commands / settings
BACKUP_CHANNEL_NAME = "bot-backup"
BACKUP_FILENAME = "bot-backup.db"
KEEP_BACKUPS = 3

# steal defaults (owner can change with ,setsteal)
STEAL_MIN, STEAL_MAX, STEAL_COOLDOWN = 0, 5, 3600

# everything is black and grey
BLACK = discord.Color(0x0B0B0C)
GREY = discord.Color(0x4B4E54)
STATS_COLOR = GREY
BOARD_COLOR = BLACK
MATCH_COLOR = BLACK
RATE_COLOR = GREY
OK_COLOR = BLACK


def _int_env(name):
    try:
        return int(os.getenv(name, "").strip())
    except ValueError:
        return 0


BACKUP_CHANNEL_ID = _int_env("BACKUP_CHANNEL_ID")   # optional; otherwise a channel named bot-backup is used
ANNOUNCE_CHANNEL_ID = _int_env("ANNOUNCE_CHANNEL_ID")

TAGLINES = [
    "Different paths, same destination.",
    "Opposites attract, chaos follows.",
    "Written in the stars. Or the RNG.",
    "Trouble looks good on you two.",
    "A dangerous kind of chemistry.",
    "Two problems, one solution.",
    "This could be the start of something loud.",
]

CLOWN_JOKES = [
    "{name} replies \"lol\" to a whole paragraph and calls it communication.",
    "{name} says \"I'll be there in 5 minutes\" from the comfort of their bed.",
    "{name} types \"wait\" and then disappears for three business days.",
    "{name} reacts 😭 to everything and calls it emotional range.",
    "{name} finished the group project by saying \"looks good to me\".",
    "{name} has 47 tabs open and none of them are what they need.",
    "{name} checks the fridge, finds nothing, and checks again in ten minutes like the food will respawn.",
    "{name} said \"last game\" nine games ago.",
    "{name} has main character energy and side quest results.",
    "{name} screenshots things \"to look at later\" and has never looked at later.",
    "{name} left the group chat on read so hard it echoed.",
    "{name} says \"I'm not tired\" while yawning in 4K.",
    "{name}'s Wi-Fi only breaks when they're losing.",
    "{name} types a long reply, deletes it, and sends \"k\".",
    "{name} set 12 alarms and is still asleep at noon.",
    "{name} is 90% vibes and 10% buffering.",
    "{name} said \"I'm going to sleep early\" at 3 AM. Again.",
    "{name} has the attention span of a notification.",
    "{name} gets lost in a hallway and blames the map.",
    "{name} is proof that ctrl+z doesn't work on conversations.",
    "{name} started an argument and left to get popcorn.",
    "{name} brought a plan to the chat and left with a snack instead.",
    "{name} has {sobs} sobs and still found something to complain about.",
    "{name} claims to be \"almost done\" with things they haven't started.",
    "{name} would lose a staring contest to a loading screen.",
    "{name} nods confidently in meetings they weren't listening to.",
    "{name} reads the rules, ignores the rules, and then asks about the rules.",
    "{name} says \"trust me\" right before every bad idea.",
    "{name} has a 100% success rate at opening the fridge and closing it empty-handed.",
    "{name} pressed \"remind me later\" so many times the phone gave up.",
    "{name} calls it \"research\" when it's just 4 hours of videos.",
    "{name} bought a planner and used it as a coaster.",
    "{name} is the reason the group chat has a mute button.",
    "With {sobs} sobs in the bank, {name} is basically a crying millionaire.",
]

# ====================== bot (kept light) ======================
intents = discord.Intents.default()
intents.message_content = True   # enable "Message Content Intent" in the dev portal
intents.members = True           # enable "Server Members Intent" in the dev portal
bot = commands.Bot(
    command_prefix=PREFIX,
    intents=intents,
    help_command=None,
    case_insensitive=True,
    max_messages=None,           # no message cache = less memory
    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
)


def emb(text=None, *, title=None, color=None):
    """Every message the bot sends is an embed in the black/grey theme."""
    return discord.Embed(title=title, description=text, color=color or BLACK)


async def say(ctx, text, *, title=None, color=None):
    return await ctx.send(embed=emb(text, title=title, color=color))


def is_bot_owner():
    """Only the bot owner (OWNER_ID) may run the command."""

    async def predicate(ctx):
        if ctx.author.id != OWNER_ID:
            raise commands.NotOwner("Owner only.")
        return True

    return commands.check(predicate)


def can_mark():
    """Owner, Administrator or Manage Roles may set up marking."""

    async def predicate(ctx):
        perms = ctx.author.guild_permissions
        if ctx.author.id == OWNER_ID or perms.administrator or perms.manage_roles:
            return True
        raise commands.MissingPermissions(["manage_roles"])

    return commands.check(predicate)


class GlobalCooldown(commands.CheckFailure):
    """Raised by the spam limiter; ignored quietly so spam can't make the bot spam back."""


# one command per user every 2 seconds (the owner is exempt) so spam can't overload the bot
global_cd = commands.CooldownMapping.from_cooldown(1, 2.0, commands.BucketType.user)


@bot.check
async def global_cooldown(ctx):
    if ctx.author.id == OWNER_ID:
        return True
    bucket = global_cd.get_bucket(ctx.message)
    if bucket.update_rate_limit():
        raise GlobalCooldown()
    return True


# >>> LOGIC START (database + pure helpers)
SCHEMA = """
CREATE TABLE IF NOT EXISTS currencies (
    guild_id INTEGER, name TEXT, emoji TEXT, PRIMARY KEY (guild_id, name));
CREATE TABLE IF NOT EXISTS wallets (
    guild_id INTEGER, currency TEXT, user_id INTEGER,
    amount INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (guild_id, currency, user_id));
CREATE TABLE IF NOT EXISTS earn_log (
    guild_id INTEGER, currency TEXT, user_id INTEGER, amount INTEGER NOT NULL, ts INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_earn ON earn_log (guild_id, currency, ts);
CREATE TABLE IF NOT EXISTS reacted (
    guild_id INTEGER, message_id INTEGER, user_id INTEGER, currency TEXT,
    author_id INTEGER, ts INTEGER, PRIMARY KEY (message_id, user_id, currency));
CREATE TABLE IF NOT EXISTS rate_commands (
    guild_id INTEGER, name TEXT, PRIMARY KEY (guild_id, name));
CREATE TABLE IF NOT EXISTS aliases (
    guild_id INTEGER, short TEXT, full TEXT, PRIMARY KEY (guild_id, short));
CREATE TABLE IF NOT EXISTS marks (
    guild_id INTEGER, user_id INTEGER, emoji TEXT, PRIMARY KEY (guild_id, user_id));
CREATE TABLE IF NOT EXISTS announce (
    guild_id INTEGER PRIMARY KEY, channel_id INTEGER);
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER, key TEXT, value TEXT, PRIMARY KEY (guild_id, key));
CREATE TABLE IF NOT EXISTS steal_cd (
    guild_id INTEGER, user_id INTEGER, ts INTEGER, PRIMARY KEY (guild_id, user_id));
"""

BUILTIN_ALIASES = {"set steal": "setsteal", "set gender": "setgenderroles"}

db = sqlite3.connect(DB_PATH)
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=NORMAL")
db.executescript(SCHEMA)
db.commit()


def migrate_old():
    """Copy data from the first version's tables (balances / settings / reactions), once."""
    try:
        have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        with db:
            if "balances" in have:
                db.execute("INSERT OR IGNORE INTO wallets SELECT guild_id, 'sob', user_id, amount FROM balances")
                db.execute("ALTER TABLE balances RENAME TO old_balances")
            if "settings" in have:
                db.execute("INSERT OR IGNORE INTO currencies SELECT guild_id, 'sob', emoji FROM settings")
                db.execute("ALTER TABLE settings RENAME TO old_settings")
            if "reactions" in have:
                db.execute(
                    "INSERT OR IGNORE INTO reacted "
                    "SELECT guild_id, message_id, user_id, 'sob', author_id, 0 FROM reactions"
                )
                db.execute("ALTER TABLE reactions RENAME TO old_reactions")
    except sqlite3.Error as exc:
        print(f"[db] migration skipped: {exc}")


migrate_old()


def db_is_empty():
    """True for a brand-new database (nothing to lose by restoring a backup over it)."""
    for table in ("wallets", "earn_log", "reacted", "rate_commands", "aliases", "marks",
                  "announce", "guild_settings", "steal_cd"):
        if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            return False
    if db.execute("SELECT 1 FROM currencies WHERE name != ? OR emoji IS NOT NULL LIMIT 1",
                  (DEFAULT_CURRENCY,)).fetchone():
        return False
    return True


def norm(emoji):
    return emoji.replace("\ufe0f", "").strip()


def get_currencies(gid):
    """{name: emoji}. The default currency always exists."""
    cur = dict(db.execute("SELECT name, emoji FROM currencies WHERE guild_id=?", (gid,)).fetchall())
    if DEFAULT_CURRENCY not in cur:
        with db:
            db.execute("INSERT OR IGNORE INTO currencies VALUES (?, ?, NULL)", (gid, DEFAULT_CURRENCY))
        cur[DEFAULT_CURRENCY] = None
    if not cur[DEFAULT_CURRENCY]:
        cur[DEFAULT_CURRENCY] = DEFAULT_SOB_EMOJI   # built-in default until the owner sets another
    return cur


def currency_for_emoji(gid, emoji):
    target = norm(emoji)
    for name, e in get_currencies(gid).items():
        if e and norm(e) == target:
            return name
    return None


def currency_icon(gid, name):
    return get_currencies(gid).get(name) or ""


def get_balance(gid, cur, uid):
    row = db.execute(
        "SELECT amount FROM wallets WHERE guild_id=? AND currency=? AND user_id=?", (gid, cur, uid)
    ).fetchone()
    return row[0] if row else 0


def add_balance(gid, cur, uid, delta):
    """Call inside `with db:`. Also logs the change for the 1d / 7d views."""
    db.execute("INSERT OR IGNORE INTO wallets VALUES (?, ?, ?, 0)", (gid, cur, uid))
    db.execute(
        "UPDATE wallets SET amount = MAX(amount + ?, 0) WHERE guild_id=? AND currency=? AND user_id=?",
        (delta, gid, cur, uid),
    )
    db.execute("INSERT INTO earn_log VALUES (?, ?, ?, ?, ?)", (gid, cur, uid, delta, int(time.time())))


PERIODS = {"all": None, "1d": 86400, "7d": 7 * 86400}
PERIOD_LABELS = {"all": "All", "1d": "1d", "7d": "7d"}


def period_cutoff(period):
    secs = PERIODS[period]
    return None if secs is None else int(time.time()) - secs


def get_user_total(gid, cur, uid, period):
    if period == "all":
        return get_balance(gid, cur, uid)
    row = db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM earn_log "
        "WHERE guild_id=? AND currency=? AND user_id=? AND ts>=?",
        (gid, cur, uid, period_cutoff(period)),
    ).fetchone()
    return max(row[0], 0)


def get_rankings(gid, cur, period):
    """[(user_id, amount), ...] highest first."""
    if period == "all":
        return db.execute(
            "SELECT user_id, amount FROM wallets WHERE guild_id=? AND currency=? AND amount>0 "
            "ORDER BY amount DESC, user_id",
            (gid, cur),
        ).fetchall()
    return db.execute(
        "SELECT user_id, SUM(amount) AS s FROM earn_log WHERE guild_id=? AND currency=? AND ts>=? "
        "GROUP BY user_id HAVING s>0 ORDER BY s DESC, user_id",
        (gid, cur, period_cutoff(period)),
    ).fetchall()


def expand_alias(gid, text):
    """',fm p' -> 'findmatch ping' using saved + built-in aliases. None if nothing matches."""
    rows = db.execute("SELECT short, full FROM aliases WHERE guild_id=?", (gid,)).fetchall()
    rows += list(BUILTIN_ALIASES.items())
    tokens = text.split()
    low = [t.lower() for t in tokens]
    best = None
    for short, full in rows:
        st = short.split()
        if low[: len(st)] == st and (best is None or len(st) > len(best[0])):
            best = (st, full)
    if best is None:
        return None
    return " ".join([best[1]] + tokens[len(best[0]):])


def get_setting(gid, key, default=None):
    row = db.execute("SELECT value FROM guild_settings WHERE guild_id=? AND key=?", (gid, key)).fetchone()
    return row[0] if row else default


def set_setting(gid, key, value):
    with db:
        db.execute(
            "INSERT INTO guild_settings VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id, key) DO UPDATE SET value=excluded.value",
            (gid, key, str(value)),
        )


def make_bar(pct):
    filled = max(0, min(10, pct // 10))
    return "▰" * filled + "▱" * (10 - filled)


def fmt_duration(seconds):
    seconds = max(int(seconds), 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def get_steal_settings(gid):
    lo = int(get_setting(gid, "steal_min", STEAL_MIN))
    hi = int(get_setting(gid, "steal_max", STEAL_MAX))
    cd = int(get_setting(gid, "steal_cooldown", STEAL_COOLDOWN))
    on = get_setting(gid, "steal_on", "on") == "on"
    return lo, hi, cd, on


# >>> LOGIC END


def load_marks_cache():
    marks_cache.clear()
    for g, u, e in db.execute("SELECT guild_id, user_id, emoji FROM marks").fetchall():
        marks_cache[(g, u)] = e


marks_cache = {}
load_marks_cache()
msg_authors = {}      # message_id -> (author_id, is_bot): lets reactions count without an API call
last_active = {}      # (guild_id, user_id) -> last message time (used by findmatch / clown)
recent_matches = {}   # (guild_id, user_id) -> last few partners
background = set()
rstats = {"seen": 0, "counted": 0, "last": "nothing yet"}   # for ,sob debug
backup_state = {"channel_id": 0, "last_ts": 0, "last_changes": -1, "restored": False, "note": "not checked yet"}


def note(reason):
    rstats["last"] = f"{reason} ({time.strftime('%H:%M:%S')})"
    print(f"[reaction] {reason}")


def remember_author(message_id, author_id, is_bot):
    msg_authors[message_id] = (author_id, is_bot)
    if len(msg_authors) > 5000:
        for key in list(msg_authors)[:1000]:
            msg_authors.pop(key, None)


def spawn(coro):
    task = asyncio.create_task(coro)
    background.add(task)
    task.add_done_callback(background.discard)


# ====================== backups (remember everything across redeploys) ======================
async def find_backup_channel():
    if BACKUP_CHANNEL_ID:
        try:
            return await bot.fetch_channel(BACKUP_CHANNEL_ID)
        except discord.HTTPException as exc:
            print(f"[backup] can't open BACKUP_CHANNEL_ID {BACKUP_CHANNEL_ID}: {exc}")
    try:
        async for guild_ref in bot.fetch_guilds(limit=50):
            try:
                for channel in await guild_ref.fetch_channels():
                    if isinstance(channel, discord.TextChannel) and channel.name == BACKUP_CHANNEL_NAME:
                        return channel
            except discord.HTTPException:
                continue
    except discord.HTTPException as exc:
        print(f"[backup] couldn't list servers: {exc}")
    return None


async def latest_backup(channel):
    async for msg in channel.history(limit=50):
        if msg.author.id == bot.user.id:
            for att in msg.attachments:
                if att.filename == BACKUP_FILENAME:
                    return att
    return None


async def restore_if_needed():
    channel = await find_backup_channel()
    if channel is None:
        backup_state["note"] = f"no backup channel (create a private channel named #{BACKUP_CHANNEL_NAME})"
        print(f"[backup] {backup_state['note']}")
        return
    backup_state["channel_id"] = channel.id
    if not db_is_empty():
        backup_state["note"] = "database already has data, nothing to restore"
        return
    att = await latest_backup(channel)
    if att is None:
        backup_state["note"] = "backup channel found, no backup in it yet"
        return
    data = await att.read()
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "restore.db")
        with open(path, "wb") as fh:
            fh.write(data)
        db.commit()
        db.execute("PRAGMA journal_mode=DELETE")   # restore into a plain journal, then switch back
        src = sqlite3.connect(path)
        try:
            src.backup(db)
        finally:
            src.close()
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    db.commit()
    load_marks_cache()
    backup_state["restored"] = True
    backup_state["note"] = "restored from the latest backup"
    print("[backup] restored the database from the latest backup")


async def do_backup(force=False):
    """Upload a copy of the database to the backup channel (only if something changed)."""
    if not backup_state["channel_id"]:
        return False
    if not force and db.total_changes == backup_state["last_changes"]:
        return False
    channel = bot.get_channel(backup_state["channel_id"]) or await bot.fetch_channel(backup_state["channel_id"])
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, BACKUP_FILENAME)
        dest = sqlite3.connect(path)
        try:
            db.backup(dest)
        finally:
            dest.close()
        await channel.send(
            embed=emb(f"Database backup · <t:{int(time.time())}:f>\nKeep this channel private.", title="💾 Backup"),
            file=discord.File(path, BACKUP_FILENAME),
        )
    backup_state["last_changes"] = db.total_changes
    backup_state["last_ts"] = int(time.time())

    # keep only the newest few backups
    kept = 0
    async for msg in channel.history(limit=100):
        if msg.author.id == bot.user.id and any(a.filename == BACKUP_FILENAME for a in msg.attachments):
            kept += 1
            if kept > KEEP_BACKUPS:
                try:
                    await msg.delete()
                except discord.HTTPException:
                    pass
    return True


@tasks.loop(minutes=1)
async def backup_loop():
    try:
        await do_backup()
    except Exception:
        traceback.print_exc()


# ====================== reactions -> currency ======================
@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    try:
        if payload.guild_id is None:
            return
        currency = currency_for_emoji(payload.guild_id, str(payload.emoji))
        if currency is None:
            return
        rstats["seen"] += 1

        reactor_is_bot = bool(payload.member and payload.member.bot) or (
            bot.user is not None and payload.user_id == bot.user.id
        )
        if reactor_is_bot and get_setting(payload.guild_id, "bot_react", "on") != "on":
            return note("ignored: a bot reacted and bot reactions are off (turn on with ,sob bots on)")

        info = msg_authors.get(payload.message_id)
        if info is None:
            try:
                channel = bot.get_partial_messageable(payload.channel_id, guild_id=payload.guild_id)
                msg = await channel.fetch_message(payload.message_id)
            except discord.HTTPException as exc:
                note(f"can't read the message: {exc} - bot needs View Channel + Read Message History")
                return
            info = (msg.author.id, msg.author.bot)
            remember_author(payload.message_id, *info)

        author_id, author_is_bot = info
        if author_is_bot:
            return note("ignored: the message was written by a bot")
        if author_id == payload.user_id and get_setting(payload.guild_id, "self_react", "off") != "on":
            return note("ignored: you reacted to your OWN message (turn on with ,sob self on)")

        with db:
            cur = db.execute(
                "INSERT OR IGNORE INTO reacted VALUES (?, ?, ?, ?, ?, ?)",
                (payload.guild_id, payload.message_id, payload.user_id, currency, author_id, int(time.time())),
            )
            if cur.rowcount:   # counts once per reactor per message
                add_balance(payload.guild_id, currency, author_id, 1)
                rstats["counted"] += 1
            else:
                note("ignored: this person already reacted to that message")
    except Exception:
        traceback.print_exc()


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    try:
        if payload.guild_id is None:
            return
        currency = currency_for_emoji(payload.guild_id, str(payload.emoji))
        if currency is None:
            return
        row = db.execute(
            "SELECT author_id FROM reacted WHERE message_id=? AND user_id=? AND currency=?",
            (payload.message_id, payload.user_id, currency),
        ).fetchone()
        if not row:
            return
        with db:
            db.execute(
                "DELETE FROM reacted WHERE message_id=? AND user_id=? AND currency=?",
                (payload.message_id, payload.user_id, currency),
            )
            add_balance(payload.guild_id, currency, row[0], -1)
    except Exception:
        traceback.print_exc()


# ====================== buttons / views ======================
def not_yours():
    return emb("Run the command yourself to use these buttons.")


class PeriodButton(discord.ui.Button):
    def __init__(self, key):
        super().__init__(label=PERIOD_LABELS[key], style=discord.ButtonStyle.secondary, row=1)
        self.key = key

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if interaction.user.id != view.author_id:
            return await interaction.response.send_message(embed=not_yours(), ephemeral=True)
        view.period = self.key
        view.page = 0
        view.sync()
        await interaction.response.edit_message(embed=view.build_embed(), view=view)


class PageButton(discord.ui.Button):
    def __init__(self, emoji, delta):
        super().__init__(emoji=emoji, style=discord.ButtonStyle.secondary, row=0)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if interaction.user.id != view.author_id:
            return await interaction.response.send_message(embed=not_yours(), ephemeral=True)
        view.page = max(view.page + self.delta, 0)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)


class BaseView(discord.ui.View):
    def __init__(self, author_id):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.author_id = author_id
        self.period = "all"
        self.page = 0
        self.message = None
        self.period_buttons = {}
        for key in PERIODS:
            btn = PeriodButton(key)
            self.period_buttons[key] = btn
            self.add_item(btn)
        self.sync()

    def sync(self):
        for key, btn in self.period_buttons.items():
            btn.style = discord.ButtonStyle.primary if key == self.period else discord.ButtonStyle.secondary

    def build_embed(self):
        raise NotImplementedError

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class StatsView(BaseView):
    def __init__(self, ctx, member, currency):
        self.ctx = ctx
        self.member = member
        self.currency = currency
        super().__init__(ctx.author.id)

    def build_embed(self):
        gid = self.ctx.guild.id
        total = get_user_total(gid, self.currency, self.member.id, self.period)
        label = self.currency.capitalize()
        icon = currency_icon(gid, self.currency)
        embed = discord.Embed(title=f"{label} stats", color=STATS_COLOR)
        embed.add_field(name="User", value=self.member.mention, inline=False)
        embed.add_field(name=f"Total {label}s", value=f"`{total}` {icon}".strip(), inline=False)
        embed.set_thumbnail(url=self.member.display_avatar.url)
        embed.set_footer(
            text=f"Requested by {self.ctx.author.name}", icon_url=self.ctx.author.display_avatar.url
        )
        return embed


class LeaderboardView(BaseView):
    MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}

    def __init__(self, ctx, currency):
        self.ctx = ctx
        self.currency = currency
        super().__init__(ctx.author.id)
        self.add_item(PageButton("⬅️", -1))
        self.add_item(PageButton("➡️", +1))

    def name_of(self, user_id):
        member = self.ctx.guild.get_member(user_id)
        return member.display_name if member else "Unknown user"

    def build_embed(self):
        gid = self.ctx.guild.id
        cur = self.currency
        label = cur.capitalize()
        rows = get_rankings(gid, cur, self.period)
        total = sum(amount for _, amount in rows)
        pages = max(1, math.ceil(len(rows) / PER_PAGE))
        self.page = min(self.page, pages - 1)

        icon = currency_icon(gid, cur)
        embed = discord.Embed(title=f"{label}s Leaderboard {icon}".strip(), color=BOARD_COLOR)
        guild_icon = self.ctx.guild.icon.url if self.ctx.guild.icon else None
        embed.set_author(name=f"Server Total {label}s: {total}", icon_url=guild_icon)

        if not rows:
            embed.description = f"Nobody has any {cur}s yet."
        else:
            start = self.page * PER_PAGE
            lines = []
            for rank, (uid, amount) in enumerate(rows[start:start + PER_PAGE], start + 1):
                medal = self.MEDALS.get(rank, f"#{rank}")
                line = f"{medal} **{self.name_of(uid)}** — `{amount} {cur}s`"
                if uid == self.author_id:
                    line = f"➡️ {line} **(You)**"
                lines.append(line)
            embed.description = "\n".join(lines)

            mine = next(((r, a) for r, (u, a) in enumerate(rows, 1) if u == self.author_id), None)
            embed.add_field(
                name="Your Position",
                value=(
                    f"#{mine[0]} **{self.ctx.author.display_name}** — `{mine[1]} {cur}s`"
                    if mine else f"You don't have any {cur}s yet."
                ),
                inline=False,
            )
        embed.set_footer(text=f"Page {self.page + 1}/{pages}")
        return embed


async def send_stats(ctx, member, currency):
    view = StatsView(ctx, member or ctx.author, currency)
    view.message = await ctx.send(embed=view.build_embed(), view=view)


async def send_leaderboard(ctx, currency):
    if currency not in get_currencies(ctx.guild.id):
        return await say(ctx, f"There's no currency called `{currency}`. See `,currency list`.")
    view = LeaderboardView(ctx, currency)
    view.message = await ctx.send(embed=view.build_embed(), view=view)


async def parse_member(ctx):
    tokens = ctx.message.content.split()[1:]
    if tokens:
        try:
            return await commands.MemberConverter().convert(ctx, tokens[0])
        except commands.BadArgument:
            pass
    return ctx.author


# ====================== currency commands ======================
@bot.group(name="sob", invoke_without_command=True)
@commands.guild_only()
async def sob(ctx, member: discord.Member = None):
    """,sob [@user] -> show sob stats"""
    await send_stats(ctx, member, DEFAULT_CURRENCY)


@bot.command(name="sobs", aliases=["bal", "balance"])
@commands.guild_only()
async def sobs(ctx, member: discord.Member = None):
    """,sobs [@user] -> show sob stats with All / 1d / 7d buttons"""
    await send_stats(ctx, member, DEFAULT_CURRENCY)


async def set_emoji(ctx, currency, emoji):
    if len(emoji) > 64:
        return await say(ctx, "That doesn't look like an emoji.")
    with db:
        db.execute(
            "INSERT INTO currencies VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id, name) DO UPDATE SET emoji=excluded.emoji",
            (ctx.guild.id, currency, emoji),
        )
    await say(ctx, f"Reaction set to {emoji}. Getting it on someone's message now earns 1 {currency}.")


async def give_currency(ctx, currency, member, amount):
    if amount <= 0:
        return await say(ctx, "Amount must be above 0.")
    with db:
        add_balance(ctx.guild.id, currency, member.id, amount)
    await say(ctx, f"Gave **{amount}** {currency} to {member.mention}.")


async def take_currency(ctx, currency, member, amount):
    current = get_balance(ctx.guild.id, currency, member.id)
    if current <= 0:
        return await say(ctx, f"{member.display_name} has no {currency} to remove.")
    if amount is None:
        amount = current
    elif amount <= 0:
        return await say(ctx, "Amount must be above 0.")
    amount = min(amount, current)
    with db:
        add_balance(ctx.guild.id, currency, member.id, -amount)
    await say(ctx, f"Removed **{amount}** {currency} from {member.mention}.")


@sob.command(name="set", aliases=["emoji", "add"])
@is_bot_owner()
@commands.guild_only()
async def sob_set(ctx, emoji: str):
    """Owner only: ,sob set 😭 -> sets the reaction that earns sob"""
    await set_emoji(ctx, DEFAULT_CURRENCY, emoji)


@sob.command(name="self")
@is_bot_owner()
@commands.guild_only()
async def sob_self(ctx, state: str = None):
    """Owner only: ,sob self on|off -> do reactions on your OWN messages count?"""
    if (state or "").lower() not in ("on", "off"):
        now = get_setting(ctx.guild.id, "self_react", "off")
        return await say(ctx, f"Self-reactions are **{now}**. Use `,sob self on` or `,sob self off`.")
    set_setting(ctx.guild.id, "self_react", state.lower())
    await say(ctx, f"Reacting to your own messages now {'counts' if state.lower() == 'on' else 'does not count'}.")


@sob.command(name="bots")
@is_bot_owner()
@commands.guild_only()
async def sob_bots(ctx, state: str = None):
    """Owner only: ,sob bots on|off -> do reactions made BY bots (like this bot) count?"""
    if (state or "").lower() not in ("on", "off"):
        now = get_setting(ctx.guild.id, "bot_react", "on")
        return await say(ctx, f"Bot reactions are **{now}**. Use `,sob bots on` or `,sob bots off`.")
    set_setting(ctx.guild.id, "bot_react", state.lower())
    await say(ctx, f"Reactions made by bots now {'count' if state.lower() == 'on' else 'do not count'}.")


@sob.command(name="debug")
@is_bot_owner()
@commands.guild_only()
async def sob_debug(ctx):
    """Owner only: why aren't sobs counting? shows the bot's setup"""
    gid = ctx.guild.id
    perms = ctx.channel.permissions_for(ctx.guild.me)
    tick = lambda ok: "✅" if ok else "❌"
    embed = discord.Embed(title=f"Sob debug — {BOT_VERSION}", color=STATS_COLOR)
    embed.add_field(name="Reaction that earns sob", value=get_currencies(gid)[DEFAULT_CURRENCY], inline=False)
    embed.add_field(
        name="Bot permissions in this channel",
        value="\n".join(
            f"{tick(getattr(perms, attr))} {label}"
            for attr, label in (
                ("view_channel", "View Channel"),
                ("read_message_history", "Read Message History"),
                ("add_reactions", "Add Reactions"),
                ("send_messages", "Send Messages"),
                ("embed_links", "Embed Links"),
            )
        ),
        inline=False,
    )
    embed.add_field(name="Reacting to your own message counts", value=get_setting(gid, "self_react", "off"))
    embed.add_field(name="Bot reactions count", value=get_setting(gid, "bot_react", "on"))
    embed.add_field(name="Matching reactions seen", value=str(rstats["seen"]))
    embed.add_field(name="Counted", value=str(rstats["counted"]))
    embed.add_field(name="Last reaction result", value=rstats["last"], inline=False)
    embed.add_field(name="Backup", value=backup_state["note"], inline=False)
    await ctx.send(embed=embed)


@sob.command(name="give")
@is_bot_owner()
@commands.guild_only()
async def sob_give(ctx, member: discord.Member, amount: int):
    """Owner only: ,sob give @user amount"""
    await give_currency(ctx, DEFAULT_CURRENCY, member, amount)


@sob.command(name="remove")
@is_bot_owner()
@commands.guild_only()
async def sob_remove(ctx, member: discord.Member, amount: int = None):
    """Owner only: ,sob remove @user [amount] (all of it if no amount)"""
    await take_currency(ctx, DEFAULT_CURRENCY, member, amount)


def name_is_free(name, gid):
    """True if `name` (and the commands a currency would create) clash with nothing."""
    for n in (name, name + "s", name + "lb"):
        if bot.get_command(n):
            return False
    if name in get_currencies(gid):
        return False
    row = db.execute("SELECT 1 FROM rate_commands WHERE guild_id=? AND name=?", (gid, name)).fetchone()
    return row is None


@bot.group(name="currency", invoke_without_command=True)
@commands.guild_only()
async def currency_group(ctx):
    """,currency -> manage extra currencies (add / remove / set / give / take / list)"""
    await say(
        ctx,
        "`,currency add <name> <emoji>`\n`,currency remove <name>`\n`,currency set <name> <emoji>`\n"
        "`,currency give <name> @user amount`\n`,currency take <name> @user [amount]`\n`,currency list`",
        title="Currencies",
    )


@currency_group.command(name="add")
@is_bot_owner()
@commands.guild_only()
async def currency_add(ctx, name: str, emoji: str):
    """Owner only: ,currency add coin 🪙 -> new currency + its own leaderboard"""
    name = name.lower()
    if not re.fullmatch(r"[a-z0-9]{2,15}", name):
        return await say(ctx, "Names must be 2-15 letters/numbers.")
    if not name_is_free(name, ctx.guild.id):
        return await say(ctx, f"`{name}` clashes with an existing command or currency.")
    if len(emoji) > 64:
        return await say(ctx, "That doesn't look like an emoji.")
    with db:
        db.execute("INSERT INTO currencies VALUES (?, ?, ?)", (ctx.guild.id, name, emoji))
    await say(
        ctx,
        f"React with {emoji} on someone's message to give them 1 {name}.\n\n"
        f"Leaderboard created automatically:\n`,{name}lb` · `,leaderboard {name}`\n"
        f"Stats: `,{name}s [@user]`",
        title=f"Currency created: {name} {emoji}",
    )


@currency_group.command(name="remove")
@is_bot_owner()
@commands.guild_only()
async def currency_remove(ctx, name: str):
    """Owner only: ,currency remove coin"""
    name = name.lower()
    if name == DEFAULT_CURRENCY:
        return await say(ctx, "The default currency can't be removed.")
    if name not in get_currencies(ctx.guild.id):
        return await say(ctx, f"There's no currency called `{name}`.")
    with db:
        for table in ("currencies", "wallets", "earn_log", "reacted"):
            column = "name" if table == "currencies" else "currency"
            db.execute(f"DELETE FROM {table} WHERE guild_id=? AND {column}=?", (ctx.guild.id, name))
    await say(ctx, f"Removed the **{name}** currency and its leaderboard.")


@currency_group.command(name="set")
@is_bot_owner()
@commands.guild_only()
async def currency_set(ctx, name: str, emoji: str):
    """Owner only: ,currency set coin 🪙 -> change the earning reaction"""
    name = name.lower()
    if name not in get_currencies(ctx.guild.id):
        return await say(ctx, f"There's no currency called `{name}`.")
    await set_emoji(ctx, name, emoji)


@currency_group.command(name="give")
@is_bot_owner()
@commands.guild_only()
async def currency_give(ctx, name: str, member: discord.Member, amount: int):
    """Owner only: ,currency give coin @user 10"""
    name = name.lower()
    if name not in get_currencies(ctx.guild.id):
        return await say(ctx, f"There's no currency called `{name}`.")
    await give_currency(ctx, name, member, amount)


@currency_group.command(name="take")
@is_bot_owner()
@commands.guild_only()
async def currency_take(ctx, name: str, member: discord.Member, amount: int = None):
    """Owner only: ,currency take coin @user [amount]"""
    name = name.lower()
    if name not in get_currencies(ctx.guild.id):
        return await say(ctx, f"There's no currency called `{name}`.")
    await take_currency(ctx, name, member, amount)


@currency_group.command(name="list")
@commands.guild_only()
async def currency_list(ctx):
    """,currency list -> every currency and its commands"""
    lines = [f"{emoji or '❓'} **{name}** — `,{name}lb` · `,{name}s`"
             for name, emoji in get_currencies(ctx.guild.id).items()]
    await say(ctx, "\n".join(lines), title="Currencies")


@bot.command()
@commands.guild_only()
async def give(ctx, member: discord.Member, amount: int, currency: str = DEFAULT_CURRENCY):
    """,give @user amount [currency] -> transfers from your balance"""
    currency = currency.lower()
    if currency not in get_currencies(ctx.guild.id):
        return await say(ctx, f"There's no currency called `{currency}`.")
    if amount <= 0:
        return await say(ctx, "Amount must be above 0.")
    if member.bot or member.id == ctx.author.id:
        return await say(ctx, "You can't give to yourself or a bot.")
    gid = ctx.guild.id
    with db:
        if get_balance(gid, currency, ctx.author.id) < amount:
            return await say(ctx, f"You don't have enough {currency}.")
        add_balance(gid, currency, ctx.author.id, -amount)
        add_balance(gid, currency, member.id, amount)
    await say(ctx, f"{ctx.author.mention} gave **{amount}** {currency} to {member.mention}.")


@bot.command(aliases=["lb", "top"])
@commands.guild_only()
async def leaderboard(ctx, currency: str = DEFAULT_CURRENCY):
    """,leaderboard [currency] -> paged leaderboard with All / 1d / 7d"""
    await send_leaderboard(ctx, currency.lower())


# ====================== steal ======================
@bot.command(name="steal")
@commands.guild_only()
async def steal(ctx, member: discord.Member):
    """,steal @user -> steal 0-5 sobs from someone (1 hour cooldown)"""
    gid = ctx.guild.id
    lo, hi, cooldown, enabled = get_steal_settings(gid)
    if not enabled:
        return await say(ctx, "Stealing is turned off right now.", title="🥷 Steal")
    if member.bot or member.id == ctx.author.id:
        return await say(ctx, "You can't steal from yourself or a bot.", title="🥷 Steal")

    now = int(time.time())
    row = db.execute("SELECT ts FROM steal_cd WHERE guild_id=? AND user_id=?", (gid, ctx.author.id)).fetchone()
    if row and ctx.author.id != OWNER_ID:
        remaining = row[0] + cooldown - now
        if remaining > 0:
            return await say(ctx, f"⏳ You can steal again in **{fmt_duration(remaining)}**.", title="🥷 Steal")

    available = get_balance(gid, DEFAULT_CURRENCY, member.id)
    if available <= 0:
        return await say(ctx, f"{member.mention} has no {DEFAULT_CURRENCY} to steal.", title="🥷 Steal")

    rolled = random.randint(lo, hi)
    amount = min(rolled, available)
    with db:
        db.execute(
            "INSERT INTO steal_cd VALUES (?, ?, ?) ON CONFLICT(guild_id, user_id) DO UPDATE SET ts=excluded.ts",
            (gid, ctx.author.id, now),
        )
        if amount > 0:
            add_balance(gid, DEFAULT_CURRENCY, member.id, -amount)
            add_balance(gid, DEFAULT_CURRENCY, ctx.author.id, amount)

    icon = currency_icon(gid, DEFAULT_CURRENCY)
    if amount > 0:
        text = f"{ctx.author.mention} stole **{amount}** {DEFAULT_CURRENCY}{'s' if amount != 1 else ''} {icon} from {member.mention}!"
    else:
        text = f"{ctx.author.mention} tried to steal from {member.mention} but came back empty-handed."
    embed = emb(text, title="🥷 Steal", color=GREY)
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text=f"Next steal in {fmt_duration(cooldown)}")
    await ctx.send(embed=embed)


@bot.command(name="setsteal")
@is_bot_owner()
@commands.guild_only()
async def setsteal(ctx, *args: str):
    """Owner only: ,setsteal [min] [max] | cooldown <minutes> | on|off | reset @user"""
    gid = ctx.guild.id
    if args:
        first = args[0].lower()
        if first in ("on", "off"):
            set_setting(gid, "steal_on", first)
        elif first in ("cooldown", "cd") and len(args) > 1 and args[1].isdigit():
            set_setting(gid, "steal_cooldown", int(args[1]) * 60)
        elif first == "reset" and len(args) > 1:
            try:
                target = await commands.MemberConverter().convert(ctx, args[1])
            except commands.BadArgument:
                return await say(ctx, "I couldn't find that member.")
            with db:
                db.execute("DELETE FROM steal_cd WHERE guild_id=? AND user_id=?", (gid, target.id))
            return await say(ctx, f"Steal cooldown reset for {target.mention}.", title="🥷 Steal")
        elif first.isdigit():
            lo, hi = (int(args[0]), int(args[1])) if len(args) > 1 and args[1].isdigit() else (0, int(args[0]))
            if not (0 <= lo <= hi <= 1_000_000):
                return await say(ctx, "Use `,setsteal <min> <max>` with 0 <= min <= max.")
            set_setting(gid, "steal_min", lo)
            set_setting(gid, "steal_max", hi)
        else:
            return await say(
                ctx,
                "`,setsteal 0 5` — amount range\n`,setsteal cooldown 60` — minutes\n"
                "`,setsteal on` / `off`\n`,setsteal reset @user` — clear someone's cooldown",
                title="🥷 Steal settings",
            )
    lo, hi, cd, on = get_steal_settings(gid)
    await say(
        ctx,
        f"Status: **{'on' if on else 'off'}**\nAmount: **{lo}–{hi}** {DEFAULT_CURRENCY}\nCooldown: **{fmt_duration(cd)}**",
        title="🥷 Steal settings",
        color=GREY,
    )


# ====================== findmatch ======================
GENDER_WORDS = {"male": "male", "m": "male", "boy": "male", "female": "female", "f": "female", "girl": "female"}
SETGENDER_USAGE = (
    "Usage: `,setgenderroles male @Role` and `,setgenderroles female @Role`\n"
    "(or both at once: `,setgenderroles @MaleRole @FemaleRole`)"
)
GENDER_NOT_SET = (
    "Gender roles aren't set up yet. The bot owner needs to run "
    "`,setgenderroles male @Role` and `,setgenderroles female @Role`."
)


def gender_roles(guild):
    """(male_role, female_role) or (None, None) if not set up / deleted."""
    male_id = get_setting(guild.id, "male_role")
    female_id = get_setting(guild.id, "female_role")
    if not male_id or not female_id:
        return None, None
    return guild.get_role(int(male_id)), guild.get_role(int(female_id))


@bot.command(name="setgenderroles", aliases=["setgender"])
@is_bot_owner()
@commands.guild_only()
async def setgenderroles(ctx, *, args: str = ""):
    """Owner only: ,setgenderroles male @Role | ,setgenderroles female @Role | ,setgenderroles @Male @Female"""
    tokens = args.split()
    if not tokens:
        return await say(ctx, SETGENDER_USAGE)

    roles = [ctx.guild.get_role(int(i)) for i in re.findall(r"<@&(\d+)>", args)]   # in typed order
    roles = [r for r in roles if r]

    if tokens[0].lower() in GENDER_WORDS:                  # ,setgenderroles male @Role
        gender = GENDER_WORDS[tokens[0].lower()]
        other = "female" if gender == "male" else "male"
        if roles:
            role = roles[0]
        else:
            rest = args.split(None, 1)[1] if len(tokens) > 1 else ""
            if not rest:
                return await say(ctx, SETGENDER_USAGE)
            try:
                role = await commands.RoleConverter().convert(ctx, rest)
            except commands.BadArgument:
                return await say(ctx, "I couldn't find that role. Mention it like `@RoleName`.")
        if get_setting(ctx.guild.id, f"{other}_role") == str(role.id):
            return await say(ctx, f"That role is already the {other} role. Pick a different one.")
        set_setting(ctx.guild.id, f"{gender}_role", role.id)
        msg = f"**{gender.capitalize()}** role set to {role.mention}."
        if not get_setting(ctx.guild.id, f"{other}_role"):
            msg += f"\nNow set the {other} one: `,setgenderroles {other} @Role`"
        return await say(ctx, msg)

    if len(roles) == 2 and roles[0] != roles[1]:           # ,setgenderroles @Male @Female
        set_setting(ctx.guild.id, "male_role", roles[0].id)
        set_setting(ctx.guild.id, "female_role", roles[1].id)
        return await say(ctx, f"Gender roles set: male = {roles[0].mention}, female = {roles[1].mention}")
    await say(ctx, SETGENDER_USAGE)


@bot.command(name="genderroles")
@commands.guild_only()
async def genderroles(ctx):
    """,genderroles -> shows which roles are male / female"""
    embed = discord.Embed(title="Gender roles", color=MATCH_COLOR)
    for gender in ("male", "female"):
        role_id = get_setting(ctx.guild.id, f"{gender}_role")
        role = ctx.guild.get_role(int(role_id)) if role_id else None
        if role:
            count = len([m for m in role.members if not m.bot])
            embed.add_field(name=gender.capitalize(), value=f"{role.mention} — {count} members")
        else:
            embed.add_field(name=gender.capitalize(), value=f"Not set — `,setgenderroles {gender} @Role`")
    await ctx.send(embed=embed)


def pick_partner(guild_id, author_id, pool):
    """Weighted random: skips recent partners, prefers people who've been active lately."""
    recent = recent_matches.get((guild_id, author_id), [])
    candidates = [m for m in pool if m.id not in recent] or pool
    now = time.time()
    weights = []
    for m in candidates:
        seen = last_active.get((guild_id, m.id))
        if seen and now - seen < 3 * 86400:
            weights.append(4)
        elif seen and now - seen < 14 * 86400:
            weights.append(2)
        else:
            weights.append(1)
    return random.choices(candidates, weights=weights, k=1)[0]


def choose_pair(guild, author):
    """(a, b, error). Males match females, females match males; no gender role = random male + female."""
    male_role, female_role = gender_roles(guild)
    if not male_role or not female_role:
        return None, None, GENDER_NOT_SET
    males = [m for m in male_role.members if not m.bot]
    females = [m for m in female_role.members if not m.bot]
    is_male = male_role in author.roles
    is_female = female_role in author.roles

    if is_male != is_female:
        pool = [m for m in (females if is_male else males) if m.id != author.id]
        if not pool:
            return None, None, f"I couldn't find any {'female' if is_male else 'male'} members to match."
        return author, pick_partner(guild.id, author.id, pool), None

    pool_m = [m for m in males if m.id != author.id]
    pool_f = [m for m in females if m.id != author.id]
    if not pool_m or not pool_f:
        return None, None, "I couldn't find both male and female members to match."
    return pick_partner(guild.id, 0, pool_m), pick_partner(guild.id, 0, pool_f), None


def make_match_embed(guild, a, b, requester):
    gender_ids = {int(get_setting(guild.id, k) or 0) for k in ("male_role", "female_role")}
    skip = gender_ids | {guild.id}   # guild.id is the @everyone role
    shared = len((set(r.id for r in a.roles) & set(r.id for r in b.roles)) - skip)

    rng = random.Random(f"{min(a.id, b.id)}-{max(a.id, b.id)}")   # same pair = same base score
    score = min(100, rng.randint(35, 80) + 5 * min(shared, 4))
    tagline = rng.choice(TAGLINES)

    for x, y in ((a, b), (b, a)):
        history = recent_matches.setdefault((guild.id, x.id), [])
        history.append(y.id)
        del history[:-5]

    embed = discord.Embed(title="💞 Match Found", description=f"**{a.display_name}** ❤ **{b.display_name}**", color=MATCH_COLOR)
    embed.set_author(name=a.display_name, icon_url=a.display_avatar.url)
    embed.set_thumbnail(url=b.display_avatar.url)
    embed.add_field(name="Compatibility", value=f"`{make_bar(score)}` **{score}%**", inline=False)
    embed.add_field(name="Shared roles", value=str(shared))
    embed.add_field(name="Vibe", value=f"*{tagline}*")
    embed.set_footer(text=f"Requested by {requester.name}", icon_url=requester.display_avatar.url)
    return embed


class MatchView(discord.ui.View):
    def __init__(self, author_id):
        super().__init__(timeout=60)
        self.author_id = author_id
        self.message = None
        self.last = 0.0

    @discord.ui.button(label="Rematch", emoji="🔄", style=discord.ButtonStyle.secondary)
    async def rematch(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await interaction.response.send_message(embed=not_yours(), ephemeral=True)
        if time.time() - self.last < 4:
            return await interaction.response.send_message(embed=emb("⏳ Wait a few seconds."), ephemeral=True)
        self.last = time.time()
        a, b, err = choose_pair(interaction.guild, interaction.user)
        if err:
            return await interaction.response.send_message(embed=emb(err), ephemeral=True)
        await interaction.response.edit_message(embed=make_match_embed(interaction.guild, a, b, interaction.user), view=self)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


@bot.command(name="findmatch", aliases=["fm"])
@commands.guild_only()
@commands.cooldown(1, 10, commands.BucketType.user)
async def findmatch(ctx, mode: str = None):
    """,findmatch -> males match with females and females with males. ,findmatch ping -> pings you both."""
    ping = (mode or "").lower() in ("ping", "p")

    a, b, err = choose_pair(ctx.guild, ctx.author)
    if err:
        ctx.command.reset_cooldown(ctx)
        return await say(ctx, err)

    loading = await ctx.send(embed=emb("✦ finding the best match for you ✦"))
    await asyncio.sleep(1)
    embed = make_match_embed(ctx.guild, a, b, ctx.author)

    if ping:
        try:
            await loading.delete()
        except discord.HTTPException:
            pass
        await ctx.send(f"{a.mention} ❤️ {b.mention}", embed=embed)   # mentions only ping in message text
    else:
        view = MatchView(ctx.author.id)
        await loading.edit(embed=embed, view=view)
        view.message = loading


# ====================== clown ======================
def random_member(guild):
    pool = [m for m in guild.members if not m.bot]
    if not pool:
        return None
    now = time.time()
    weights = [3 if (last_active.get((guild.id, m.id)) or 0) > now - 3 * 86400 else 1 for m in pool]
    return random.choices(pool, weights=weights, k=1)[0]


@bot.command(name="clown")
@commands.guild_only()
@commands.cooldown(1, 5, commands.BucketType.user)
async def clown(ctx, member: discord.Member = None):
    """,clown [@user] -> a random joke about someone (random person if you don't pick)"""
    target = member or random_member(ctx.guild)
    if target is None:
        return await say(ctx, "Nobody to clown on.")
    sobs_now = get_balance(ctx.guild.id, DEFAULT_CURRENCY, target.id)
    joke = random.choice(CLOWN_JOKES).format(name=f"**{target.display_name}**", sobs=sobs_now)
    level = random.randint(1, 100)
    embed = emb(joke, title="🤡 Clown report", color=GREY)
    embed.add_field(name="Clown level", value=f"`{make_bar(level)}` {level}%", inline=False)
    embed.set_thumbnail(url=target.display_avatar.url)
    embed.set_footer(text=f"Requested by {ctx.author.name}", icon_url=ctx.author.display_avatar.url)
    await ctx.send(embed=embed)


# ====================== custom meter commands (,command add randi) ======================
async def run_rate(ctx, name):
    member = await parse_member(ctx)
    pct = random.randint(0, 100)
    msg = await ctx.send(embed=emb("🔍 scanning...", color=RATE_COLOR))
    await asyncio.sleep(1)
    embed = discord.Embed(
        description=f"**{member.display_name}** is **{pct}%** {name}\n`{make_bar(pct)}` {pct}%",
        color=RATE_COLOR,
    )
    embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
    await msg.edit(embed=embed)


@bot.group(name="command", invoke_without_command=True)
@commands.guild_only()
async def command_group(ctx):
    """,command -> manage custom meter commands (add / remove / list)"""
    await say(ctx, "`,command add <name>`\n`,command remove <name>`\n`,command list`", title="Custom commands")


@command_group.command(name="add")
@is_bot_owner()
@commands.guild_only()
async def command_add(ctx, name: str):
    """Owner only: ,command add randi -> creates ,randi ('X is 27% randi' meter)"""
    name = name.lower().lstrip(PREFIX)
    if not re.fullmatch(r"[a-z0-9_]{2,20}", name):
        return await say(ctx, "Names must be 2-20 letters/numbers.")
    if not name_is_free(name, ctx.guild.id):
        return await say(ctx, f"`{name}` clashes with an existing command or currency.")
    with db:
        db.execute("INSERT INTO rate_commands VALUES (?, ?)", (ctx.guild.id, name))
    await say(ctx, f"Try `,{name}` or `,{name} @user` — it shows how {name} you are.", title=f"Command created: ,{name}")


@command_group.command(name="remove")
@is_bot_owner()
@commands.guild_only()
async def command_remove(ctx, name: str):
    """Owner only: ,command remove randi"""
    name = name.lower().lstrip(PREFIX)
    with db:
        cur = db.execute("DELETE FROM rate_commands WHERE guild_id=? AND name=?", (ctx.guild.id, name))
    await say(ctx, f"Removed `,{name}`." if cur.rowcount else f"There's no custom command `,{name}`.")


@command_group.command(name="list")
@commands.guild_only()
async def command_list(ctx):
    """,command list -> all custom meter commands"""
    rows = db.execute("SELECT name FROM rate_commands WHERE guild_id=?", (ctx.guild.id,)).fetchall()
    text = ", ".join(f"`,{n}`" for (n,) in rows) or "None yet. The owner can use `,command add <name>`."
    await say(ctx, text[:4000], title="Custom commands", color=RATE_COLOR)


# ====================== aliases (,alias add fm p = findmatch ping) ======================
@bot.group(name="alias", invoke_without_command=True)
@commands.guild_only()
async def alias_group(ctx):
    """,alias -> manage short forms of commands (add / remove / list)"""
    await say(ctx, "`,alias add fm p = findmatch ping`\n`,alias remove fm p`\n`,alias list`", title="Aliases")


@alias_group.command(name="add")
@is_bot_owner()
@commands.guild_only()
async def alias_add(ctx, *, text: str):
    """Owner only: ,alias add fm p = findmatch ping"""
    if "=" not in text:
        return await say(ctx, "Use: `,alias add fm p = findmatch ping`")
    short, full = (part.strip().lstrip(PREFIX) for part in text.split("=", 1))
    short = " ".join(short.lower().split())
    full = " ".join(full.split())
    if not short or not full:
        return await say(ctx, "Use: `,alias add fm p = findmatch ping`")
    with db:
        db.execute(
            "INSERT INTO aliases VALUES (?, ?, ?) ON CONFLICT(guild_id, short) DO UPDATE SET full=excluded.full",
            (ctx.guild.id, short, full),
        )
    await say(ctx, f"`,{short}` → `,{full}`", title="Alias saved")


@alias_group.command(name="remove")
@is_bot_owner()
@commands.guild_only()
async def alias_remove(ctx, *, short: str):
    """Owner only: ,alias remove fm p"""
    short = " ".join(short.lower().lstrip(PREFIX).split())
    with db:
        cur = db.execute("DELETE FROM aliases WHERE guild_id=? AND short=?", (ctx.guild.id, short))
    await say(ctx, f"Removed alias `,{short}`." if cur.rowcount else f"There's no alias `,{short}`.")


@alias_group.command(name="list")
@commands.guild_only()
async def alias_list(ctx):
    """,alias list -> all short forms"""
    rows = db.execute("SELECT short, full FROM aliases WHERE guild_id=? ORDER BY short", (ctx.guild.id,)).fetchall()
    text = "\n".join(f"`,{s}` → `,{f}`" for s, f in rows) or "No aliases yet."
    await say(ctx, text[:4000], title="Aliases")


# ====================== marking (bot reacts to a user's messages) ======================
async def probe_emoji(ctx, emoji):
    """Check the bot can use the emoji by reacting to the command message."""
    try:
        await ctx.message.add_reaction(emoji)
        await ctx.message.remove_reaction(emoji, bot.user)
        return True
    except discord.HTTPException:
        return False


@bot.command(name="mark")
@can_mark()
@commands.guild_only()
async def mark(ctx, member: discord.Member, emoji: str):
    """,mark @user <emoji> -> the bot reacts to everything that user sends (Manage Roles)"""
    if not await probe_emoji(ctx, emoji):
        return await say(ctx, "I can't use that emoji. Try a normal emoji or one from this server.")
    with db:
        db.execute(
            "INSERT INTO marks VALUES (?, ?, ?) ON CONFLICT(guild_id, user_id) DO UPDATE SET emoji=excluded.emoji",
            (ctx.guild.id, member.id, emoji),
        )
    marks_cache[(ctx.guild.id, member.id)] = emoji
    await say(ctx, f"Marked {member.mention} with {emoji}.")


@bot.command(name="unmark")
@can_mark()
@commands.guild_only()
async def unmark(ctx, member: discord.Member):
    """,unmark @user -> stop reacting to that user (Manage Roles)"""
    with db:
        db.execute("DELETE FROM marks WHERE guild_id=? AND user_id=?", (ctx.guild.id, member.id))
    marks_cache.pop((ctx.guild.id, member.id), None)
    await say(ctx, f"Unmarked {member.mention}.")


@bot.command(name="marks")
@commands.guild_only()
async def marks(ctx):
    """,marks -> who is currently marked"""
    rows = [(u, e) for (g, u), e in marks_cache.items() if g == ctx.guild.id]
    text = "\n".join(f"<@{u}> {e}" for u, e in rows) or "Nobody is marked."
    await say(ctx, text[:4000], title="Marked users")


# ====================== ping / announcements / backup ======================
def fmt_uptime(seconds):
    seconds = int(seconds)
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return (f"{d}d " if d else "") + f"{h}h {m}m {s}s"


@bot.command(name="ping")
async def ping(ctx):
    """,ping -> shows the bot is active"""
    embed = discord.Embed(title="🏓 Pong!", color=GREY)
    embed.add_field(name="Latency", value=f"`{round(bot.latency * 1000)} ms`")
    embed.add_field(name="Uptime", value=f"`{fmt_uptime(time.time() - START_TIME)}`")
    embed.set_footer(text=f"Version {BOT_VERSION}")
    await ctx.send(embed=embed)


@bot.group(name="announce", invoke_without_command=True)
@commands.guild_only()
async def announce_group(ctx):
    """,announce -> online announcements (set / off)"""
    await say(ctx, "`,announce set [#channel]`\n`,announce off`", title="Announcements")


@announce_group.command(name="set")
@is_bot_owner()
@commands.guild_only()
async def announce_set(ctx, channel: discord.TextChannel = None):
    """Owner only: the bot posts 'online' here every time it starts"""
    channel = channel or ctx.channel
    with db:
        db.execute(
            "INSERT INTO announce VALUES (?, ?) ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id",
            (ctx.guild.id, channel.id),
        )
    await say(ctx, f"I'll announce when I'm online in {channel.mention}.")


@announce_group.command(name="off")
@is_bot_owner()
@commands.guild_only()
async def announce_off(ctx):
    """Owner only: turn the online announcement off"""
    with db:
        db.execute("DELETE FROM announce WHERE guild_id=?", (ctx.guild.id,))
    await say(ctx, "Online announcements turned off.")


@bot.group(name="backup", invoke_without_command=True)
@is_bot_owner()
@commands.guild_only()
async def backup_group(ctx):
    """Owner only: ,backup now | ,backup status -> the automatic database backup"""
    await say(ctx, "`,backup now` — save a backup right now\n`,backup status` — is it working?", title="Backup")


@backup_group.command(name="now")
@is_bot_owner()
@commands.guild_only()
async def backup_now(ctx):
    """Owner only: save a backup right now (do this before updating the bot)"""
    if not backup_state["channel_id"]:
        return await say(ctx, f"No backup channel yet. Create a private text channel named **#{BACKUP_CHANNEL_NAME}** "
                              "(only you and the bot can see it) and restart the bot.", title="Backup")
    try:
        await do_backup(force=True)
    except discord.HTTPException as exc:
        return await say(ctx, f"Backup failed: {exc}\nThe bot needs View Channel, Send Messages, Attach Files "
                              "and Read Message History in the backup channel.", title="Backup")
    await say(ctx, "Backup saved.", title="💾 Backup")


@backup_group.command(name="status")
@is_bot_owner()
@commands.guild_only()
async def backup_status(ctx):
    """Owner only: shows the backup channel and the last backup time"""
    channel = f"<#{backup_state['channel_id']}>" if backup_state["channel_id"] else "not found"
    last = f"<t:{backup_state['last_ts']}:R>" if backup_state["last_ts"] else "none this session"
    embed = discord.Embed(title="💾 Backup status", color=GREY)
    embed.add_field(name="Channel", value=channel)
    embed.add_field(name="Last backup", value=last)
    embed.add_field(name="At startup", value=backup_state["note"], inline=False)
    embed.add_field(name="Needs", value=f"A private channel named **#{BACKUP_CHANNEL_NAME}** — or set the "
                                        "`BACKUP_CHANNEL_ID` variable. Bot permissions: View Channel, Send Messages, "
                                        "Attach Files, Read Message History.", inline=False)
    await ctx.send(embed=embed)


# ====================== help panel ======================
def help_categories(gid):
    """{category: (emoji, [(usage, description), ...])}"""
    cats = {}
    money = [
        ("`,sobs [@user]`", "stats card with All / 1d / 7d buttons (`,sob`, `,bal`)"),
        ("`,leaderboard [currency]`", "paged leaderboard (`,lb`, `,top`)"),
        ("`,give @user amount [currency]`", "send currency to someone"),
        ("`,steal @user`", "steal 0–5 sobs (1 hour cooldown)"),
    ]
    for name in get_currencies(gid):
        if name != DEFAULT_CURRENCY:
            money.append((f"`,{name}s [@user]` · `,{name}lb`", f"{name} stats and leaderboard"))
    cats["Currency"] = ("💰", money)

    cats["Match"] = ("💞", [
        ("`,findmatch`", "males match with females, females with males (`,fm`)"),
        ("`,findmatch ping`", "same, and pings you both (`,fm p`)"),
        ("`,genderroles`", "shows the male / female roles"),
    ])

    fun = [("`,clown [@user]`", "a random joke about someone (random person if you don't pick)")]
    for (n,) in db.execute("SELECT name FROM rate_commands WHERE guild_id=?", (gid,)).fetchall():
        fun.append((f"`,{n} [@user]`", f"how {n} you are"))
    cats["Fun"] = ("🤡", fun)

    cats["Marking"] = ("📌", [
        ("`,mark @user <emoji>`", "the bot reacts to their messages (needs Manage Roles)"),
        ("`,unmark @user`", "stop marking someone"),
        ("`,marks`", "who is marked"),
    ])

    cats["Info"] = ("ℹ️", [
        ("`,help [command]`", "this panel, or details for one command"),
        ("`,ping`", "is the bot active?"),
        ("`,currency list`", "all currencies"),
        ("`,command list`", "custom meter commands"),
        ("`,alias list`", "short forms"),
    ])

    aliases = db.execute("SELECT short, full FROM aliases WHERE guild_id=? ORDER BY short", (gid,)).fetchall()
    if aliases:
        cats["Short forms"] = ("🔗", [(f"`,{s}`", f"runs `,{f}`") for s, f in aliases])

    cats["Owner"] = ("👑", [
        ("`,sob set <emoji>`", "reaction that earns sob"),
        ("`,sob give @user n` · `,sob remove @user [n]`", "add / remove sobs"),
        ("`,sob self on|off` · `,sob bots on|off`", "own / bot reactions count"),
        ("`,sob debug`", "why aren't sobs counting?"),
        ("`,currency add|remove|set|give|take`", "manage extra currencies"),
        ("`,command add|remove <name>`", "custom meter commands"),
        ("`,alias add|remove`", "short forms like `fm p = findmatch ping`"),
        ("`,setsteal`", "steal range, cooldown, on/off, reset"),
        ("`,setgenderroles male|female @Role`", "gender roles for matching"),
        ("`,announce set|off`", "online announcement"),
        ("`,backup now|status`", "database backup"),
    ])
    return cats


def command_count():
    return len(set(bot.walk_commands()))


def help_home_embed():
    embed = discord.Embed(
        title=f"{bot.user.name} • Help",
        description="Choose a category below.\nUse `,help <command>` for details.\n\n"
                    f"**{command_count()} commands**",
        color=BLACK,
    )
    if bot.user.display_avatar:
        embed.set_thumbnail(url=bot.user.display_avatar.url)
    embed.set_footer(text=f"Version {BOT_VERSION}")
    return embed


def help_category_embed(gid, name):
    emoji, entries = help_categories(gid)[name]
    lines = [f"{usage} — {desc}" for usage, desc in entries]
    embed = discord.Embed(title=f"{emoji} {name}", description="\n".join(lines)[:4000], color=GREY)
    embed.set_footer(text="Use ,help <command> for details")
    return embed


class HelpSelect(discord.ui.Select):
    def __init__(self, gid):
        options = [discord.SelectOption(label="Home", emoji="🏠", value="__home__")]
        for name, (emoji, entries) in help_categories(gid).items():
            options.append(discord.SelectOption(label=name, emoji=emoji, description=f"{len(entries)} commands", value=name))
        super().__init__(placeholder="Select a category", options=options, min_values=1, max_values=1)
        self.gid = gid

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.view.author_id:
            return await interaction.response.send_message(embed=not_yours(), ephemeral=True)
        choice = self.values[0]
        embed = help_home_embed() if choice == "__home__" else help_category_embed(self.gid, choice)
        await interaction.response.edit_message(embed=embed, view=self.view)


class HelpView(discord.ui.View):
    def __init__(self, author_id, gid):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.author_id = author_id
        self.message = None
        self.add_item(HelpSelect(gid))

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


@bot.command(name="help", aliases=["commands", "cmds"])
@commands.guild_only()
async def help_command(ctx, *, name: str = None):
    """,help [command] -> the command panel, or details for one command"""
    if name:
        cmd = bot.get_command(name.lower().lstrip(PREFIX).strip())
        if cmd is None:
            return await say(ctx, f"There's no command called `{name}`. Try `,help`.")
        text = (cmd.help or "No description.").strip()
        embed = discord.Embed(title=f",{cmd.qualified_name}", description=text, color=GREY)
        embed.add_field(name="Usage", value=f"`,{cmd.qualified_name} {cmd.signature}`".replace(" `", "`"), inline=False)
        if cmd.aliases:
            embed.add_field(name="Short names", value=" ".join(f"`,{a}`" for a in cmd.aliases))
        if isinstance(cmd, commands.Group) and cmd.commands:
            embed.add_field(name="Subcommands", value=" ".join(f"`{c.name}`" for c in cmd.commands), inline=False)
        return await ctx.send(embed=embed)

    view = HelpView(ctx.author.id, ctx.guild.id)
    view.message = await ctx.send(embed=help_home_embed(), view=view)


# ====================== message routing ======================
dyn_cd = commands.CooldownMapping.from_cooldown(1, 4.0, commands.BucketType.user)


async def run_dynamic(ctx):
    """Custom meter commands and the auto-made currency commands (,coinlb / ,coins)."""
    name = (ctx.invoked_with or "").lower()
    if not name or ctx.guild is None:
        return
    gid = ctx.guild.id

    is_rate = db.execute("SELECT 1 FROM rate_commands WHERE guild_id=? AND name=?", (gid, name)).fetchone()
    currency = None
    want_board = False
    if not is_rate:
        for cur in get_currencies(gid):
            if name in (cur, cur + "s"):
                currency = cur
            elif name == cur + "lb":
                currency, want_board = cur, True
    if not is_rate and currency is None:
        return

    wait = dyn_cd.get_bucket(ctx.message).update_rate_limit()
    if wait:
        return await say(ctx, f"⏳ Wait **{math.ceil(wait)}s** before using this again.")

    if is_rate:
        await run_rate(ctx, name)
    elif want_board:
        await send_leaderboard(ctx, currency)
    else:
        await send_stats(ctx, await parse_member(ctx), currency)


async def mark_message(message, emoji):
    try:
        await message.add_reaction(emoji)
    except discord.HTTPException:
        pass


@bot.event
async def on_message(message: discord.Message):
    try:
        remember_author(message.id, message.author.id, message.author.bot)
        if message.author.bot or message.guild is None:
            return

        last_active[(message.guild.id, message.author.id)] = time.time()

        emoji = marks_cache.get((message.guild.id, message.author.id))
        if emoji:
            spawn(mark_message(message, emoji))

        content = message.content
        if content.startswith(PREFIX):
            expanded = expand_alias(message.guild.id, content[len(PREFIX):])
            if expanded is not None:
                message.content = PREFIX + expanded
            ctx = await bot.get_context(message)
            if ctx.valid:
                await bot.invoke(ctx)
            else:
                await run_dynamic(ctx)
    except Exception:
        traceback.print_exc()


# ====================== errors / startup ======================
@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandOnCooldown):
        await say(ctx, f"⏳ Wait **{math.ceil(error.retry_after)}s** before using this again.")
    elif isinstance(error, commands.NotOwner):
        await say(ctx, "Only the bot owner can use that.")
    elif isinstance(error, commands.MissingPermissions):
        need = ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
        await say(ctx, f"You need the **{need}** permission to use that.")
    elif isinstance(error, commands.MissingRequiredArgument):
        usage = f"{PREFIX}{ctx.command.qualified_name} {ctx.command.signature}".strip()
        await say(ctx, f"Missing `{error.param.name}`. Usage: `{usage}`\nAll commands: `,help`")
    elif isinstance(error, commands.BadArgument):
        await say(ctx, f"Usage problem: {error}")
    elif isinstance(error, (commands.CommandNotFound, commands.NoPrivateMessage, commands.CheckFailure)):
        pass
    else:
        original = getattr(error, "original", error)
        traceback.print_exception(type(original), original, original.__traceback__)
        try:
            await say(ctx, "Something went wrong, try again in a moment.")
        except discord.HTTPException:
            pass


@tasks.loop(hours=1)
async def housekeeping():
    """Keeps the database and memory small."""
    now = int(time.time())
    with db:
        db.execute("DELETE FROM earn_log WHERE ts < ?", (now - 8 * 86400,))
        db.execute("DELETE FROM reacted WHERE ts > 0 AND ts < ?", (now - 30 * 86400,))
    cutoff = time.time() - 30 * 86400
    for key in [k for k, t in last_active.items() if t < cutoff]:
        last_active.pop(key, None)


@bot.event
async def setup_hook():
    try:
        await restore_if_needed()   # runs before the bot sees any events
    except Exception:
        traceback.print_exc()
    backup_state["last_changes"] = db.total_changes
    housekeeping.start()
    backup_loop.start()


announced = False


@bot.event
async def on_ready():
    global announced
    print(f"Logged in as {bot.user} - code version {BOT_VERSION}")
    if announced:   # on_ready also fires after reconnects
        return
    announced = True

    channel_ids = {row[0] for row in db.execute("SELECT channel_id FROM announce").fetchall()}
    if ANNOUNCE_CHANNEL_ID:
        channel_ids.add(ANNOUNCE_CHANNEL_ID)
    embed = discord.Embed(
        title="🟢 Bot is online",
        description=f"**{bot.user.name}** is active ({BOT_VERSION}).\nLatency: `{round(bot.latency * 1000)} ms`\n"
                    f"Backup: {backup_state['note']}",
        color=BLACK,
        timestamp=discord.utils.utcnow(),
    )
    for channel_id in channel_ids:
        channel = bot.get_channel(channel_id)
        if channel is None:
            continue
        try:
            await channel.send(embed=embed)
        except discord.HTTPException as exc:
            print(f"[announce] can't post in {channel_id}: {exc}")


token = os.getenv("DISCORD_TOKEN")
if not token:
    raise RuntimeError("DISCORD_TOKEN is not set")
bot.run(token.strip())
