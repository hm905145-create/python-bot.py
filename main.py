import asyncio
import math
import os
import random
import re
import sqlite3
import time
import traceback

import discord
from discord.ext import commands, tasks

# ====================== config ======================
PREFIX = ","
OWNER_ID = 402746365089677322                    # Discord user ID of the bot owner
DB_PATH = os.getenv("DB_PATH", "currency.db")    # point at a Railway volume to keep data
DEFAULT_CURRENCY = "sob"
PER_PAGE = 10
VIEW_TIMEOUT = 120
AUTO_REPLIES = {"envy": "envy is a rundi"}       # trigger word -> reply
AUTO_REPLY_COOLDOWN = 4                          # seconds, per channel
START_TIME = time.time()
BOT_VERSION = "v7"                               # shown in ,ping / ,help / startup log
DEFAULT_SOB_EMOJI = os.getenv("SOB_EMOJI", "\U0001F62D")   # earns sob even before ,sob set

STATS_COLOR = discord.Color.from_str("#4E6A7B")
BOARD_COLOR = discord.Color.from_str("#5865F2")
MATCH_COLOR = discord.Color.from_str("#5865F2")
RATE_COLOR = discord.Color.from_str("#5A1FE0")
OK_COLOR = discord.Color.from_str("#2ECC71")

TAGLINES = [
    "Different paths, same destination.",
    "Opposites attract, chaos follows.",
    "Written in the stars. Or the RNG.",
    "Trouble looks good on you two.",
    "A dangerous kind of chemistry.",
]


def _int_env(name):
    try:
        return int(os.getenv(name, "").strip())
    except ValueError:
        return 0


ANNOUNCE_CHANNEL_ID = _int_env("ANNOUNCE_CHANNEL_ID")   # optional: survives redeploys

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
"""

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


def norm(emoji):
    return emoji.replace("\ufe0f", "").strip()


def get_currencies(gid):
    """{name: emoji or None}. The default currency always exists."""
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
    """',fm p' -> 'findmatch ping' using the saved aliases. None if nothing matches."""
    rows = db.execute("SELECT short, full FROM aliases WHERE guild_id=?", (gid,)).fetchall()
    if not rows:
        return None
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
    filled = pct // 10
    return "\u25B0" * filled + "\u25B1" * (10 - filled)


# >>> LOGIC END

marks_cache = {
    (g, u): e for g, u, e in db.execute("SELECT guild_id, user_id, emoji FROM marks").fetchall()
}
msg_authors = {}   # message_id -> (author_id, is_bot): lets reactions count without an API call
auto_last = {}     # channel_id -> last auto-reply time
background = set()
rstats = {"seen": 0, "counted": 0, "last": "nothing yet"}   # for ,sob debug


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
class PeriodButton(discord.ui.Button):
    def __init__(self, key):
        super().__init__(label=PERIOD_LABELS[key], style=discord.ButtonStyle.secondary, row=1)
        self.key = key

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if interaction.user.id != view.author_id:
            return await interaction.response.send_message(
                "Run the command yourself to use these buttons.", ephemeral=True
            )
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
            return await interaction.response.send_message(
                "Run the command yourself to use these buttons.", ephemeral=True
            )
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
    MEDALS = {1: "\U0001F947", 2: "\U0001F948", 3: "\U0001F949"}

    def __init__(self, ctx, currency):
        self.ctx = ctx
        self.currency = currency
        super().__init__(ctx.author.id)
        self.add_item(PageButton("\u2B05\uFE0F", -1))
        self.add_item(PageButton("\u27A1\uFE0F", +1))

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
                line = f"{medal} **{self.name_of(uid)}** \u2014 `{amount} {cur}s`"
                if uid == self.author_id:
                    line = f"\u27A1\uFE0F {line} **(You)**"
                lines.append(line)
            embed.description = "\n".join(lines)

            mine = next(((r, a) for r, (u, a) in enumerate(rows, 1) if u == self.author_id), None)
            embed.add_field(
                name="Your Position",
                value=(
                    f"#{mine[0]} **{self.ctx.author.display_name}** \u2014 `{mine[1]} {cur}s`"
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
        return await ctx.send(f"There's no currency called `{currency}`. See `,currency list`.")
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
    """,sob [@user] -> show stats"""
    await send_stats(ctx, member, DEFAULT_CURRENCY)


@bot.command(name="sobs", aliases=["bal", "balance"])
@commands.guild_only()
async def sobs(ctx, member: discord.Member = None):
    """,sobs [@user] -> show stats"""
    await send_stats(ctx, member, DEFAULT_CURRENCY)


async def set_emoji(ctx, currency, emoji):
    if len(emoji) > 64:
        return await ctx.send("That doesn't look like an emoji.")
    with db:
        db.execute(
            "INSERT INTO currencies VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id, name) DO UPDATE SET emoji=excluded.emoji",
            (ctx.guild.id, currency, emoji),
        )
    await ctx.send(f"Reaction set to {emoji}. Getting it on someone's message now earns 1 {currency}.")


async def give_currency(ctx, currency, member, amount):
    if amount <= 0:
        return await ctx.send("Amount must be above 0.")
    with db:
        add_balance(ctx.guild.id, currency, member.id, amount)
    await ctx.send(f"Gave **{amount}** {currency} to {member.mention}.")


async def take_currency(ctx, currency, member, amount):
    current = get_balance(ctx.guild.id, currency, member.id)
    if current <= 0:
        return await ctx.send(f"{member.display_name} has no {currency} to remove.")
    if amount is None:
        amount = current
    elif amount <= 0:
        return await ctx.send("Amount must be above 0.")
    amount = min(amount, current)
    with db:
        add_balance(ctx.guild.id, currency, member.id, -amount)
    await ctx.send(f"Removed **{amount}** {currency} from {member.mention}.")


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
        return await ctx.send(f"Self-reactions are **{now}**. Use `,sob self on` or `,sob self off`.")
    set_setting(ctx.guild.id, "self_react", state.lower())
    await ctx.send(f"Reacting to your own messages now {'counts' if state.lower() == 'on' else 'does not count'}.")


@sob.command(name="bots")
@is_bot_owner()
@commands.guild_only()
async def sob_bots(ctx, state: str = None):
    """Owner only: ,sob bots on|off -> do reactions made BY bots (like this bot) count?"""
    if (state or "").lower() not in ("on", "off"):
        now = get_setting(ctx.guild.id, "bot_react", "on")
        return await ctx.send(f"Bot reactions are **{now}**. Use `,sob bots on` or `,sob bots off`.")
    set_setting(ctx.guild.id, "bot_react", state.lower())
    await ctx.send(f"Reactions made by bots now {'count' if state.lower() == 'on' else 'do not count'}.")


@sob.command(name="debug")
@is_bot_owner()
@commands.guild_only()
async def sob_debug(ctx):
    """Owner only: why aren't sobs counting? shows the bot's setup"""
    gid = ctx.guild.id
    perms = ctx.channel.permissions_for(ctx.guild.me)
    mark = lambda ok: "\u2705" if ok else "\u274C"
    emoji = get_currencies(gid)[DEFAULT_CURRENCY]
    embed = discord.Embed(title=f"Sob debug \u2014 {BOT_VERSION}", color=STATS_COLOR)
    embed.add_field(name="Reaction that earns sob", value=emoji, inline=False)
    embed.add_field(
        name="Bot permissions in this channel",
        value="\n".join(
            f"{mark(getattr(perms, attr))} {label}"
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
    embed.add_field(name="Database file", value=f"`{DB_PATH}`", inline=False)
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
    await ctx.send(
        "`,currency add <name> <emoji>` \u00B7 `,currency remove <name>` \u00B7 `,currency set <name> <emoji>` "
        "\u00B7 `,currency give <name> @user amount` \u00B7 `,currency take <name> @user [amount]` "
        "\u00B7 `,currency list`"
    )


@currency_group.command(name="add")
@is_bot_owner()
@commands.guild_only()
async def currency_add(ctx, name: str, emoji: str):
    """Owner only: ,currency add coin 🪙 -> new currency + its own leaderboard"""
    name = name.lower()
    if not re.fullmatch(r"[a-z0-9]{2,15}", name):
        return await ctx.send("Names must be 2-15 letters/numbers.")
    if not name_is_free(name, ctx.guild.id):
        return await ctx.send(f"`{name}` clashes with an existing command or currency.")
    if len(emoji) > 64:
        return await ctx.send("That doesn't look like an emoji.")
    with db:
        db.execute("INSERT INTO currencies VALUES (?, ?, ?)", (ctx.guild.id, name, emoji))
    embed = discord.Embed(
        title=f"Currency created: {name} {emoji}",
        description=(
            f"React with {emoji} on someone's message to give them 1 {name}.\n\n"
            f"Leaderboard created automatically:\n"
            f"`,{name}lb` \u00B7 `,leaderboard {name}`\n"
            f"Stats: `,{name}s [@user]`"
        ),
        color=OK_COLOR,
    )
    await ctx.send(embed=embed)


@currency_group.command(name="remove")
@is_bot_owner()
@commands.guild_only()
async def currency_remove(ctx, name: str):
    """Owner only: ,currency remove coin"""
    name = name.lower()
    if name == DEFAULT_CURRENCY:
        return await ctx.send("The default currency can't be removed.")
    if name not in get_currencies(ctx.guild.id):
        return await ctx.send(f"There's no currency called `{name}`.")
    with db:
        for table in ("currencies", "wallets", "earn_log", "reacted"):
            column = "name" if table == "currencies" else "currency"
            db.execute(f"DELETE FROM {table} WHERE guild_id=? AND {column}=?", (ctx.guild.id, name))
    await ctx.send(f"Removed the **{name}** currency and its leaderboard.")


@currency_group.command(name="set")
@is_bot_owner()
@commands.guild_only()
async def currency_set(ctx, name: str, emoji: str):
    """Owner only: ,currency set coin 🪙 -> change the earning reaction"""
    name = name.lower()
    if name not in get_currencies(ctx.guild.id):
        return await ctx.send(f"There's no currency called `{name}`.")
    await set_emoji(ctx, name, emoji)


@currency_group.command(name="give")
@is_bot_owner()
@commands.guild_only()
async def currency_give(ctx, name: str, member: discord.Member, amount: int):
    name = name.lower()
    if name not in get_currencies(ctx.guild.id):
        return await ctx.send(f"There's no currency called `{name}`.")
    await give_currency(ctx, name, member, amount)


@currency_group.command(name="take")
@is_bot_owner()
@commands.guild_only()
async def currency_take(ctx, name: str, member: discord.Member, amount: int = None):
    name = name.lower()
    if name not in get_currencies(ctx.guild.id):
        return await ctx.send(f"There's no currency called `{name}`.")
    await take_currency(ctx, name, member, amount)


@currency_group.command(name="list")
@commands.guild_only()
async def currency_list(ctx):
    unknown = "\u2753"
    lines = []
    for name, emoji in get_currencies(ctx.guild.id).items():
        lines.append(f"{emoji or unknown} **{name}** \u2014 `,{name}lb` \u00B7 `,{name}s`")
    await ctx.send(embed=discord.Embed(title="Currencies", description="\n".join(lines), color=BOARD_COLOR))


@bot.command()
@commands.guild_only()
async def give(ctx, member: discord.Member, amount: int, currency: str = DEFAULT_CURRENCY):
    """,give @user amount [currency] -> transfers from your balance"""
    currency = currency.lower()
    if currency not in get_currencies(ctx.guild.id):
        return await ctx.send(f"There's no currency called `{currency}`.")
    if amount <= 0:
        return await ctx.send("Amount must be above 0.")
    if member.bot or member.id == ctx.author.id:
        return await ctx.send("You can't give to yourself or a bot.")
    gid = ctx.guild.id
    with db:
        if get_balance(gid, currency, ctx.author.id) < amount:
            return await ctx.send(f"You don't have enough {currency}.")
        add_balance(gid, currency, ctx.author.id, -amount)
        add_balance(gid, currency, member.id, amount)
    await ctx.send(f"{ctx.author.mention} gave **{amount}** {currency} to {member.mention}.")


@bot.command(aliases=["lb", "top"])
@commands.guild_only()
async def leaderboard(ctx, currency: str = DEFAULT_CURRENCY):
    """,leaderboard [currency] -> paged leaderboard with All / 1d / 7d"""
    await send_leaderboard(ctx, currency.lower())


# ====================== findmatch ======================
def build_match_embed(a, b, score, tagline):
    embed = discord.Embed(
        title="\u2764\ufe0f Match Results",
        description=f"**{a.display_name}** and **{b.display_name}**\nCompatibility: **{score}%**",
        color=discord.Color.from_str("#C8102E"),
    )
    embed.set_author(name=a.display_name, icon_url=a.display_avatar.url)
    embed.set_thumbnail(url=b.display_avatar.url)
    embed.add_field(name="\u2726  \u2726  \u2726", value=f"*{tagline}*", inline=False)
    embed.set_footer(text=f"{a.display_name} \u2764 {b.display_name}")
    return embed


def gender_roles(guild):
    """(male_role, female_role) or (None, None) if not set up / deleted."""
    male_id = get_setting(guild.id, "male_role")
    female_id = get_setting(guild.id, "female_role")
    if not male_id or not female_id:
        return None, None
    return guild.get_role(int(male_id)), guild.get_role(int(female_id))


GENDER_WORDS = {"male": "male", "m": "male", "boy": "male", "female": "female", "f": "female", "girl": "female"}
SETGENDER_USAGE = (
    "Usage: `,setgenderroles male @Role` and `,setgenderroles female @Role`\n"
    "(or both at once: `,setgenderroles @MaleRole @FemaleRole`)"
)


@bot.command(name="setgenderroles", aliases=["setgender"])
@is_bot_owner()
@commands.guild_only()
async def setgenderroles(ctx, *, args: str = ""):
    """Owner only: ,setgenderroles male @Role | ,setgenderroles female @Role | ,setgenderroles @Male @Female"""
    quiet = discord.AllowedMentions.none()
    tokens = args.split()
    if not tokens:
        return await ctx.send(SETGENDER_USAGE)

    # roles in the order they were typed (role mentions look like <@&123>)
    roles = [ctx.guild.get_role(int(i)) for i in re.findall(r"<@&(\d+)>", args)]
    roles = [r for r in roles if r]

    if tokens[0].lower() in GENDER_WORDS:                  # ,setgenderroles male @Role
        gender = GENDER_WORDS[tokens[0].lower()]
        other = "female" if gender == "male" else "male"
        if roles:
            role = roles[0]
        else:
            rest = args.split(None, 1)[1] if len(tokens) > 1 else ""
            if not rest:
                return await ctx.send(SETGENDER_USAGE)
            try:
                role = await commands.RoleConverter().convert(ctx, rest)
            except commands.BadArgument:
                return await ctx.send("I couldn't find that role. Mention it like `@RoleName`.")
        if get_setting(ctx.guild.id, f"{other}_role") == str(role.id):
            return await ctx.send(f"That role is already the {other} role. Pick a different one.")
        set_setting(ctx.guild.id, f"{gender}_role", role.id)
        msg = f"**{gender.capitalize()}** role set to {role.mention}."
        if not get_setting(ctx.guild.id, f"{other}_role"):
            msg += f"\nNow set the {other} one: `,setgenderroles {other} @Role`"
        return await ctx.send(msg, allowed_mentions=quiet)

    if len(roles) == 2 and roles[0] != roles[1]:           # ,setgenderroles @Male @Female
        set_setting(ctx.guild.id, "male_role", roles[0].id)
        set_setting(ctx.guild.id, "female_role", roles[1].id)
        return await ctx.send(
            f"Gender roles set: male = {roles[0].mention}, female = {roles[1].mention}",
            allowed_mentions=quiet,
        )
    await ctx.send(SETGENDER_USAGE)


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
            embed.add_field(name=gender.capitalize(), value=f"{role.mention} \u2014 {count} members")
        else:
            embed.add_field(name=gender.capitalize(), value=f"Not set \u2014 `,setgenderroles {gender} @Role`")
    await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="findmatch")
@commands.guild_only()
@commands.cooldown(1, 10, commands.BucketType.user)
async def findmatch(ctx, mode: str = None):
    """,findmatch -> males are matched with females and females with males. ,findmatch ping -> pings you both."""
    ping = (mode or "").lower() in ("ping", "p")

    male_role, female_role = gender_roles(ctx.guild)
    if not male_role or not female_role:
        ctx.command.reset_cooldown(ctx)
        return await ctx.send(
            "Gender roles aren't set up yet. The bot owner needs to run `,setgenderroles male @Role` and `,setgenderroles female @Role`."
        )

    males = [m for m in male_role.members if not m.bot]
    females = [m for m in female_role.members if not m.bot]
    author_male = male_role in ctx.author.roles
    author_female = female_role in ctx.author.roles

    if author_male and not author_female:        # male -> random female
        pool = [m for m in females if m.id != ctx.author.id]
        a, b = ctx.author, (random.choice(pool) if pool else None)
        wanted = "female"
    elif author_female and not author_male:      # female -> random male
        pool = [m for m in males if m.id != ctx.author.id]
        a, b = ctx.author, (random.choice(pool) if pool else None)
        wanted = "male"
    else:                                        # no gender role: random male + random female
        pool_m = [m for m in males if m.id != ctx.author.id]
        pool_f = [m for m in females if m.id != ctx.author.id]
        a = random.choice(pool_m) if pool_m else None
        b = random.choice(pool_f) if pool_f else None
        wanted = "male and female"

    if a is None or b is None:
        ctx.command.reset_cooldown(ctx)
        return await ctx.send(f"I couldn't find any {wanted} members to match.")

    loading = await ctx.send(
        embed=discord.Embed(description="\u2726 finding the best match for you \u2726", color=MATCH_COLOR)
    )
    rng = random.Random(f"{min(a.id, b.id)}-{max(a.id, b.id)}")   # same pair = same score
    score = rng.randint(1, 100)
    embed = build_match_embed(a, b, score, rng.choice(TAGLINES))

    await asyncio.sleep(1)
    if ping:
        try:
            await loading.delete()
        except discord.HTTPException:
            pass
        await ctx.send(f"{a.mention} \u2764\ufe0f {b.mention}", embed=embed)
    else:
        await loading.edit(content="\u2764\ufe0f **Match Found!**", embed=embed)


# ====================== custom meter commands (,command add gay) ======================
async def run_rate(ctx, name):
    member = await parse_member(ctx)
    pct = random.randint(0, 100)
    msg = await ctx.send(embed=discord.Embed(description="\U0001F50D scanning...", color=RATE_COLOR))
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
    await ctx.send("`,command add <name>` \u00B7 `,command remove <name>` \u00B7 `,command list`")


@command_group.command(name="add")
@is_bot_owner()
@commands.guild_only()
async def command_add(ctx, name: str):
    """Owner only: ,command add gay -> creates ,gay ('X is 27% gay' meter)"""
    name = name.lower().lstrip(PREFIX)
    if not re.fullmatch(r"[a-z0-9_]{2,20}", name):
        return await ctx.send("Names must be 2-20 letters/numbers.")
    if not name_is_free(name, ctx.guild.id):
        return await ctx.send(f"`{name}` clashes with an existing command or currency.")
    with db:
        db.execute("INSERT INTO rate_commands VALUES (?, ?)", (ctx.guild.id, name))
    embed = discord.Embed(
        title=f"Command created: ,{name}",
        description=f"Try `,{name}` or `,{name} @user` \u2014 it shows how {name} you are.",
        color=OK_COLOR,
    )
    await ctx.send(embed=embed)


@command_group.command(name="remove")
@is_bot_owner()
@commands.guild_only()
async def command_remove(ctx, name: str):
    name = name.lower().lstrip(PREFIX)
    with db:
        cur = db.execute("DELETE FROM rate_commands WHERE guild_id=? AND name=?", (ctx.guild.id, name))
    await ctx.send(f"Removed `,{name}`." if cur.rowcount else f"There's no custom command `,{name}`.")


@command_group.command(name="list")
@commands.guild_only()
async def command_list(ctx):
    rows = db.execute("SELECT name FROM rate_commands WHERE guild_id=?", (ctx.guild.id,)).fetchall()
    text = ", ".join(f"`,{n}`" for (n,) in rows) or "None yet. Owner can use `,command add <name>`."
    await ctx.send(embed=discord.Embed(title="Custom commands", description=text[:4000], color=RATE_COLOR))


# ====================== aliases (,alias add fm p = findmatch ping) ======================
@bot.group(name="alias", invoke_without_command=True)
@commands.guild_only()
async def alias_group(ctx):
    await ctx.send("`,alias add fm p = findmatch ping` \u00B7 `,alias remove fm p` \u00B7 `,alias list`")


@alias_group.command(name="add")
@is_bot_owner()
@commands.guild_only()
async def alias_add(ctx, *, text: str):
    """Owner only: ,alias add fm p = findmatch ping"""
    if "=" not in text:
        return await ctx.send("Use: `,alias add fm p = findmatch ping`")
    short, full = (part.strip().lstrip(PREFIX) for part in text.split("=", 1))
    short = " ".join(short.lower().split())
    full = " ".join(full.split())
    if not short or not full:
        return await ctx.send("Use: `,alias add fm p = findmatch ping`")
    with db:
        db.execute(
            "INSERT INTO aliases VALUES (?, ?, ?) ON CONFLICT(guild_id, short) DO UPDATE SET full=excluded.full",
            (ctx.guild.id, short, full),
        )
    await ctx.send(f"Alias saved: `,{short}` \u2192 `,{full}`")


@alias_group.command(name="remove")
@is_bot_owner()
@commands.guild_only()
async def alias_remove(ctx, *, short: str):
    short = " ".join(short.lower().lstrip(PREFIX).split())
    with db:
        cur = db.execute("DELETE FROM aliases WHERE guild_id=? AND short=?", (ctx.guild.id, short))
    await ctx.send(f"Removed alias `,{short}`." if cur.rowcount else f"There's no alias `,{short}`.")


@alias_group.command(name="list")
@commands.guild_only()
async def alias_list(ctx):
    rows = db.execute("SELECT short, full FROM aliases WHERE guild_id=? ORDER BY short", (ctx.guild.id,)).fetchall()
    text = "\n".join(f"`,{s}` \u2192 `,{f}`" for s, f in rows) or "No aliases yet."
    await ctx.send(embed=discord.Embed(title="Aliases", description=text[:4000], color=BOARD_COLOR))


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
        return await ctx.send("I can't use that emoji. Try a normal emoji or one from this server.")
    with db:
        db.execute(
            "INSERT INTO marks VALUES (?, ?, ?) ON CONFLICT(guild_id, user_id) DO UPDATE SET emoji=excluded.emoji",
            (ctx.guild.id, member.id, emoji),
        )
    marks_cache[(ctx.guild.id, member.id)] = emoji
    await ctx.send(f"Marked {member.mention} with {emoji}.")


@bot.command(name="unmark")
@can_mark()
@commands.guild_only()
async def unmark(ctx, member: discord.Member):
    with db:
        db.execute("DELETE FROM marks WHERE guild_id=? AND user_id=?", (ctx.guild.id, member.id))
    marks_cache.pop((ctx.guild.id, member.id), None)
    await ctx.send(f"Unmarked {member.mention}.")


@bot.command(name="marks")
@commands.guild_only()
async def marks(ctx):
    rows = [(u, e) for (g, u), e in marks_cache.items() if g == ctx.guild.id]
    text = "\n".join(f"<@{u}> {e}" for u, e in rows) or "Nobody is marked."
    await ctx.send(embed=discord.Embed(title="Marked users", description=text[:4000], color=BOARD_COLOR),
                   allowed_mentions=discord.AllowedMentions.none())


# ====================== ping / announcements / command list ======================
def fmt_uptime(seconds):
    seconds = int(seconds)
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return (f"{d}d " if d else "") + f"{h}h {m}m {s}s"


@bot.command(name="ping")
async def ping(ctx):
    """,ping -> shows the bot is active"""
    embed = discord.Embed(title="\U0001F3D3 Pong!", color=OK_COLOR)
    embed.add_field(name="Latency", value=f"`{round(bot.latency * 1000)} ms`")
    embed.add_field(name="Uptime", value=f"`{fmt_uptime(time.time() - START_TIME)}`")
    embed.set_footer(text=f"Version {BOT_VERSION}")
    await ctx.send(embed=embed)


@bot.group(name="announce", invoke_without_command=True)
@commands.guild_only()
async def announce_group(ctx):
    await ctx.send("`,announce set [#channel]` \u00B7 `,announce off`")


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
    await ctx.send(f"I'll announce when I'm online in {channel.mention}.")


@announce_group.command(name="off")
@is_bot_owner()
@commands.guild_only()
async def announce_off(ctx):
    with db:
        db.execute("DELETE FROM announce WHERE guild_id=?", (ctx.guild.id,))
    await ctx.send("Online announcements turned off.")


@bot.command(name="help", aliases=["commands", "cmds"])
@commands.guild_only()
async def help_command(ctx):
    """,help -> everything the bot can do"""
    gid = ctx.guild.id
    embed = discord.Embed(title="All commands", description=f"Prefix: `{PREFIX}`", color=BOARD_COLOR)

    money = [
        "`,sobs [@user]` \u2014 stats (also `,sob` / `,bal`)",
        "`,leaderboard [currency]` \u2014 top list (`,lb` / `,top`)",
        "`,give @user amount [currency]` \u2014 send currency",
    ]
    for name in get_currencies(gid):
        if name != DEFAULT_CURRENCY:
            money.append(f"`,{name}s [@user]` \u00B7 `,{name}lb` \u2014 the {name} currency")
    embed.add_field(name="Currency", value="\n".join(money)[:1000], inline=False)

    fun = [
        "`,findmatch` \u2014 males get matched with females, females with males",
        "`,findmatch ping` \u2014 and ping you both",
        "`,genderroles` \u2014 shows the male / female roles",
    ]
    custom = db.execute("SELECT name FROM rate_commands WHERE guild_id=?", (gid,)).fetchall()
    if custom:
        fun.append("Meters: " + ", ".join(f"`,{n}`" for (n,) in custom) + " (add `@user` to rate someone)")
    embed.add_field(name="Fun", value="\n".join(fun)[:1000], inline=False)

    embed.add_field(
        name="Marking (Manage Roles)",
        value="`,mark @user <emoji>` \u2014 bot reacts to their messages\n`,unmark @user` \u00B7 `,marks`",
        inline=False,
    )
    embed.add_field(
        name="Info",
        value="`,help` \u2014 this list\n`,ping` \u2014 is the bot active?\n"
              "`,currency list` \u00B7 `,command list` \u00B7 `,alias list`",
        inline=False,
    )

    aliases = db.execute("SELECT short, full FROM aliases WHERE guild_id=? ORDER BY short", (gid,)).fetchall()
    if aliases:
        embed.add_field(
            name="Short forms",
            value="\n".join(f"`,{s}` \u2192 `,{f}`" for s, f in aliases)[:1000],
            inline=False,
        )

    embed.add_field(
        name="Owner only",
        value=(
            "`,sob set <emoji>` \u00B7 `,sob give @user n` \u00B7 `,sob remove @user [n]`\n"
            "`,sob self on|off` \u00B7 `,sob bots on|off` \u00B7 `,sob debug`\n"
            "`,currency add <name> <emoji>` \u00B7 `remove` \u00B7 `set` \u00B7 `give` \u00B7 `take`\n"
            "`,command add <name>` \u00B7 `,command remove <name>`\n"
            "`,alias add fm p = findmatch ping` \u00B7 `,alias remove fm p`\n"
            "`,setgenderroles male @Role` \u00B7 `,setgenderroles female @Role`\n"
            "`,announce set [#channel]` \u00B7 `,announce off`"
        ),
        inline=False,
    )
    embed.set_footer(text=f"Version {BOT_VERSION}")
    await ctx.send(embed=embed)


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
        return await ctx.send(f"\u23F3 Wait **{math.ceil(wait)}s** before using this again.")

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
            return

        lowered = content.lower()
        for word, reply in AUTO_REPLIES.items():
            if re.search(rf"\b{re.escape(word)}\b", lowered):
                now = time.time()
                if now - auto_last.get(message.channel.id, 0) >= AUTO_REPLY_COOLDOWN:
                    auto_last[message.channel.id] = now
                    await message.channel.send(reply)
                break
    except Exception:
        traceback.print_exc()


# ====================== errors / startup ======================
@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandOnCooldown):
        await ctx.send(f"\u23F3 Wait **{math.ceil(error.retry_after)}s** before using this again.")
    elif isinstance(error, commands.NotOwner):
        await ctx.send("Only the bot owner can use that.")
    elif isinstance(error, commands.MissingPermissions):
        need = ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
        await ctx.send(f"You need the **{need}** permission to use that.")
    elif isinstance(error, commands.MissingRequiredArgument):
        usage = f"{PREFIX}{ctx.command.qualified_name} {ctx.command.signature}".strip()
        await ctx.send(f"Missing `{error.param.name}`. Usage: `{usage}`  (all commands: `,help`)")
    elif isinstance(error, commands.BadArgument):
        await ctx.send(f"Usage problem: {error}")
    elif isinstance(error, (commands.CommandNotFound, commands.NoPrivateMessage, commands.CheckFailure)):
        pass
    else:
        original = getattr(error, "original", error)
        traceback.print_exception(type(original), original, original.__traceback__)
        try:
            await ctx.send("Something went wrong, try again in a moment.")
        except discord.HTTPException:
            pass


@tasks.loop(hours=1)
async def housekeeping():
    """Keeps the database and memory small."""
    now = int(time.time())
    with db:
        db.execute("DELETE FROM earn_log WHERE ts < ?", (now - 8 * 86400,))
        db.execute("DELETE FROM reacted WHERE ts > 0 AND ts < ?", (now - 30 * 86400,))
    for channel_id in [c for c, t in auto_last.items() if time.time() - t > 3600]:
        auto_last.pop(channel_id, None)


@bot.event
async def setup_hook():
    housekeeping.start()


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
        title="\U0001F7E2 Bot is online",
        description=f"**{bot.user.name}** is active ({BOT_VERSION}).\nLatency: `{round(bot.latency * 1000)} ms`",
        color=OK_COLOR,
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
