import asyncio
import math
import os
import random
import sqlite3
import time

import discord
from discord.ext import commands

PREFIX = ","
CURRENCY = "sob"                                  # name shown in messages
DB_PATH = os.getenv("DB_PATH", "currency.db")     # point at a Railway volume to keep data
STATS_COLOR = discord.Color.from_str("#4E6A7B")
BOARD_COLOR = discord.Color.from_str("#5865F2")
MATCH_COLOR = discord.Color.from_str("#5865F2")
PER_PAGE = 10
OWNER_ID = 402746365089677322   # Discord user ID of the bot owner
VIEW_TIMEOUT = 120

TAGLINES = [
    "Different paths, same destination.",
    "Opposites attract, chaos follows.",
    "Written in the stars. Or the RNG.",
    "Trouble looks good on you two.",
    "A dangerous kind of chemistry.",
]

intents = discord.Intents.default()
intents.message_content = True   # enable "Message Content Intent" in the dev portal
intents.members = True           # enable "Server Members Intent" in the dev portal
bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)

def is_bot_owner():
    """Check: only the bot owner (OWNER_ID) may run the command."""

    async def predicate(ctx: commands.Context) -> bool:
        if ctx.author.id != OWNER_ID:
            raise commands.NotOwner("Owner only.")
        return True

    return commands.check(predicate)


# ---------- database ----------
db = sqlite3.connect(DB_PATH)
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS settings (
        guild_id INTEGER PRIMARY KEY,
        emoji TEXT
    );
    CREATE TABLE IF NOT EXISTS balances (
        guild_id INTEGER,
        user_id INTEGER,
        amount INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS reactions (
        guild_id INTEGER,
        message_id INTEGER,
        user_id INTEGER,
        author_id INTEGER,
        PRIMARY KEY (message_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS sob_log (
        guild_id INTEGER,
        user_id INTEGER,
        amount INTEGER NOT NULL,
        ts INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_sob_log ON sob_log (guild_id, ts);
    """
)
db.commit()


def get_emoji(guild_id):
    row = db.execute("SELECT emoji FROM settings WHERE guild_id=?", (guild_id,)).fetchone()
    return row[0] if row else None


def get_balance(guild_id, user_id):
    row = db.execute(
        "SELECT amount FROM balances WHERE guild_id=? AND user_id=?", (guild_id, user_id)
    ).fetchone()
    return row[0] if row else 0


def add_balance(guild_id, user_id, delta):
    """Call inside `with db:` so it commits. Also logs the change for the 1d / 7d views."""
    db.execute("INSERT OR IGNORE INTO balances VALUES (?, ?, 0)", (guild_id, user_id))
    db.execute(
        "UPDATE balances SET amount = MAX(amount + ?, 0) WHERE guild_id=? AND user_id=?",
        (delta, guild_id, user_id),
    )
    db.execute(
        "INSERT INTO sob_log VALUES (?, ?, ?, ?)", (guild_id, user_id, delta, int(time.time()))
    )


# ---------- time windows (All / 1d / 7d) ----------
PERIODS = {"all": None, "1d": 86400, "7d": 7 * 86400}
PERIOD_LABELS = {"all": "All", "1d": "1d", "7d": "7d"}


def period_cutoff(period):
    secs = PERIODS[period]
    return None if secs is None else int(time.time()) - secs


def get_user_total(guild_id, user_id, period):
    if period == "all":
        return get_balance(guild_id, user_id)
    row = db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM sob_log WHERE guild_id=? AND user_id=? AND ts>=?",
        (guild_id, user_id, period_cutoff(period)),
    ).fetchone()
    return max(row[0], 0)


def get_rankings(guild_id, period):
    """[(user_id, amount), ...] highest first."""
    if period == "all":
        return db.execute(
            "SELECT user_id, amount FROM balances WHERE guild_id=? AND amount>0 "
            "ORDER BY amount DESC, user_id",
            (guild_id,),
        ).fetchall()
    return db.execute(
        "SELECT user_id, SUM(amount) AS s FROM sob_log WHERE guild_id=? AND ts>=? "
        "GROUP BY user_id HAVING s>0 ORDER BY s DESC, user_id",
        (guild_id, period_cutoff(period)),
    ).fetchall()


# ---------- earning via reactions ----------
@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    if payload.guild_id is None or (payload.member and payload.member.bot):
        return
    emoji = get_emoji(payload.guild_id)
    if emoji is None or str(payload.emoji) != emoji:
        return

    channel = bot.get_channel(payload.channel_id)
    if channel is None:
        return
    try:
        message = await channel.fetch_message(payload.message_id)
    except discord.HTTPException:
        return

    author = message.author
    if author.bot or author.id == payload.user_id:  # no bots, no self-reacting
        return

    with db:
        cur = db.execute(
            "INSERT OR IGNORE INTO reactions VALUES (?, ?, ?, ?)",
            (payload.guild_id, payload.message_id, payload.user_id, author.id),
        )
        if cur.rowcount:  # only counts once per reactor per message
            add_balance(payload.guild_id, author.id, 1)


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    if payload.guild_id is None:
        return
    emoji = get_emoji(payload.guild_id)
    if emoji is None or str(payload.emoji) != emoji:
        return

    row = db.execute(
        "SELECT author_id FROM reactions WHERE message_id=? AND user_id=?",
        (payload.message_id, payload.user_id),
    ).fetchone()
    if not row:
        return

    with db:
        db.execute(
            "DELETE FROM reactions WHERE message_id=? AND user_id=?",
            (payload.message_id, payload.user_id),
        )
        add_balance(payload.guild_id, row[0], -1)


# ---------- buttons / views ----------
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
            btn.style = (
                discord.ButtonStyle.primary if key == self.period else discord.ButtonStyle.secondary
            )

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
    def __init__(self, ctx, member):
        self.ctx = ctx
        self.member = member
        super().__init__(ctx.author.id)

    def build_embed(self):
        total = get_user_total(self.ctx.guild.id, self.member.id, self.period)
        embed = discord.Embed(title=f"{CURRENCY.capitalize()} stats", color=STATS_COLOR)
        embed.add_field(name="User", value=self.member.mention, inline=False)
        embed.add_field(name=f"Total {CURRENCY.capitalize()}s", value=f"`{total}` \U0001F62D", inline=False)
        embed.set_thumbnail(url=self.member.display_avatar.url)
        embed.set_footer(
            text=f"Requested by {self.ctx.author.name}", icon_url=self.ctx.author.display_avatar.url
        )
        return embed


class LeaderboardView(BaseView):
    MEDALS = {1: "\U0001F947", 2: "\U0001F948", 3: "\U0001F949"}

    def __init__(self, ctx):
        self.ctx = ctx
        super().__init__(ctx.author.id)
        self.add_item(PageButton("\u2B05\uFE0F", -1))
        self.add_item(PageButton("\u27A1\uFE0F", +1))

    def name_of(self, user_id):
        member = self.ctx.guild.get_member(user_id)
        return member.display_name if member else "Unknown user"

    def build_embed(self):
        rows = get_rankings(self.ctx.guild.id, self.period)
        total = sum(amount for _, amount in rows)
        pages = max(1, math.ceil(len(rows) / PER_PAGE))
        self.page = min(self.page, pages - 1)

        embed = discord.Embed(title=f"{CURRENCY.capitalize()}s Leaderboard \U0001F62D", color=BOARD_COLOR)
        icon = self.ctx.guild.icon.url if self.ctx.guild.icon else None
        embed.set_author(name=f"Server Total {CURRENCY.capitalize()}s: {total}", icon_url=icon)

        if not rows:
            embed.description = f"Nobody has any {CURRENCY}s yet."
        else:
            start = self.page * PER_PAGE
            lines = []
            for rank, (uid, amount) in enumerate(rows[start:start + PER_PAGE], start + 1):
                label = self.MEDALS.get(rank, f"#{rank}")
                line = f"{label} **{self.name_of(uid)}** \u2014 `{amount} {CURRENCY}s`"
                if uid == self.author_id:
                    line = f"\u27A1\uFE0F {line} **(You)**"
                lines.append(line)
            embed.description = "\n".join(lines)

            mine = next(((r, a) for r, (u, a) in enumerate(rows, 1) if u == self.author_id), None)
            embed.add_field(
                name="Your Position",
                value=(
                    f"#{mine[0]} **{self.ctx.author.display_name}** \u2014 `{mine[1]} {CURRENCY}s`"
                    if mine else f"You don't have any {CURRENCY}s yet."
                ),
                inline=False,
            )
        embed.set_footer(text=f"Page {self.page + 1}/{pages}")
        return embed


async def send_stats(ctx, member):
    member = member or ctx.author
    view = StatsView(ctx, member)
    view.message = await ctx.send(embed=view.build_embed(), view=view)


# ---------- sob commands ----------
@bot.group(name="sob", invoke_without_command=True)
@commands.guild_only()
async def sob(ctx, member: discord.Member = None):
    """,sob [@user] -> show stats"""
    await send_stats(ctx, member)


@bot.command(name="sobs", aliases=["bal", "balance"])
@commands.guild_only()
async def sobs(ctx, member: discord.Member = None):
    """,sobs [@user] -> show stats"""
    await send_stats(ctx, member)


@sob.command(name="give")
@is_bot_owner()
@commands.guild_only()
async def sob_give(ctx, member: discord.Member, amount: int):
    """Owner only: ,sob give @user amount -> creates currency, takes from nobody"""
    if amount <= 0:
        return await ctx.send("Amount must be above 0.")
    with db:
        add_balance(ctx.guild.id, member.id, amount)
    await ctx.send(f"Gave **{amount}** {CURRENCY} to {member.mention}.")


@sob.command(name="remove")
@is_bot_owner()
@commands.guild_only()
async def sob_remove(ctx, member: discord.Member, amount: int = None):
    """Owner only: ,sob remove @user [amount] -> removes sob (all of it if no amount given)"""
    current = get_balance(ctx.guild.id, member.id)
    if current <= 0:
        return await ctx.send(f"{member.display_name} has no {CURRENCY} to remove.")
    if amount is None:
        amount = current
    elif amount <= 0:
        return await ctx.send("Amount must be above 0.")
    amount = min(amount, current)
    with db:
        add_balance(ctx.guild.id, member.id, -amount)
    await ctx.send(f"Removed **{amount}** {CURRENCY} from {member.mention}.")


@sob.command(name="emoji")
@is_bot_owner()
@commands.guild_only()
async def sob_emoji(ctx, emoji: str):
    """Owner only: ,sob emoji \U0001F62D -> sets the reaction that earns currency"""
    with db:
        db.execute(
            "INSERT INTO settings VALUES (?, ?) ON CONFLICT(guild_id) DO UPDATE SET emoji=excluded.emoji",
            (ctx.guild.id, emoji),
        )
    await ctx.send(f"Reaction set to {emoji}. Getting it on your messages now earns 1 {CURRENCY}.")


@bot.command()
@commands.guild_only()
async def give(ctx, member: discord.Member, amount: int):
    """,give @user amount -> transfers from your balance"""
    if amount <= 0:
        return await ctx.send("Amount must be above 0.")
    if member.bot or member.id == ctx.author.id:
        return await ctx.send("You can't give to yourself or a bot.")

    with db:
        if get_balance(ctx.guild.id, ctx.author.id) < amount:
            return await ctx.send(f"You don't have enough {CURRENCY}.")
        add_balance(ctx.guild.id, ctx.author.id, -amount)
        add_balance(ctx.guild.id, member.id, amount)
    await ctx.send(f"{ctx.author.mention} gave **{amount}** {CURRENCY} to {member.mention}.")


@bot.command(aliases=["lb", "top"])
@commands.guild_only()
async def leaderboard(ctx):
    """,leaderboard -> paged leaderboard with All / 1d / 7d"""
    view = LeaderboardView(ctx)
    view.message = await ctx.send(embed=view.build_embed(), view=view)


# ---------- findmatch ----------


def build_match_embed(a: discord.Member, b: discord.Member, score: int, tagline: str) -> discord.Embed:
    embed = discord.Embed(
        title="\u2764\ufe0f Match Results",
        description=(
            f"**{a.display_name}** and **{b.display_name}**\n"
            f"Compatibility: **{score}%**"
        ),
        color=discord.Color.from_str("#C8102E"),
    )
    embed.set_author(name=a.display_name, icon_url=a.display_avatar.url)
    embed.set_thumbnail(url=b.display_avatar.url)
    embed.add_field(name="\u2726  \u2726  \u2726", value=f"*{tagline}*", inline=False)
    embed.set_footer(text=f"{a.display_name} \u2764 {b.display_name}")
    return embed


@bot.command(name="findmatch")
@commands.guild_only()
@commands.cooldown(1, 10, commands.BucketType.user)
async def findmatch(ctx, mode: str = None):
    """,findmatch -> matches YOU with a random member. ,findmatch ping -> pings you both."""
    ping = (mode or "").lower() == "ping"

    others = [m for m in ctx.guild.members if not m.bot and m.id != ctx.author.id]
    if not others:
        ctx.command.reset_cooldown(ctx)
        return await ctx.send("I need at least 2 members to make a match.")

    loading = await ctx.send(
        embed=discord.Embed(description="\u2726 finding the best match for you \u2726", color=MATCH_COLOR)
    )
    a, b = ctx.author, random.choice(others)  # you + a random member

    # Same pair always gets the same score and tagline
    rng = random.Random(f"{min(a.id, b.id)}-{max(a.id, b.id)}")
    score = rng.randint(1, 100)
    tagline = rng.choice(TAGLINES)
    embed = build_match_embed(a, b, score, tagline)

    await asyncio.sleep(1)
    if ping:
        # a fresh message so the mentions actually notify
        try:
            await loading.delete()
        except discord.HTTPException:
            pass
        await ctx.send(
            f"{a.mention} \u2764\ufe0f {b.mention}",
            embed=embed,
            allowed_mentions=discord.AllowedMentions(users=True),
        )
    else:
        await loading.edit(content="\u2764\ufe0f **Match Found!**", embed=embed)


# ---------- events ----------
@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandOnCooldown):
        await ctx.send(f"\u23F3 Wait **{math.ceil(error.retry_after)}s** before using this again.")
    elif isinstance(error, commands.NotOwner):
        await ctx.send("Only the bot owner can use that.")
    elif isinstance(error, commands.MissingPermissions):
        await ctx.send("You don't have permission to use that.")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"Missing argument: `{error.param.name}`.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send(f"Usage problem: {error}")
    elif isinstance(error, (commands.CommandNotFound, commands.NoPrivateMessage)):
        pass
    else:
        raise error


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")


token = os.getenv("DISCORD_TOKEN")
if not token:
    raise RuntimeError("DISCORD_TOKEN is not set")
bot.run(token.strip())
