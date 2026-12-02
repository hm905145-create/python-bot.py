import json
import os
import random
import sqlite3
import time

import discord
from discord.ext import commands

try:  # optional: load DISCORD_TOKEN / OWNER_ID from a local .env file
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# ---------- config ----------
PREFIX = ","
CURRENCY = "sob"                      # name shown in messages
DB_PATH = "currency.db"
MATCH_DATA_FILE = "match_config.json"
RED = discord.Color.from_str("#C8102E")

# Owner identification.
# Best: set OWNER_ID to the owner's numeric Discord user ID (env var or edit below).
# Fallback (only used while OWNER_ID is 0): match on the account username.
OWNER_ID = int(os.environ.get("OWNER_ID", "0"))
OWNER_USERNAME = "drinksblood."

intents = discord.Intents.default()
intents.message_content = True   # enable "Message Content Intent" in the dev portal
intents.members = True           # enable "Server Members Intent" in the dev portal
bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)


def is_bot_owner():
    """Check: only the bot owner (drinksblood.) may run the command."""

    async def predicate(ctx: commands.Context) -> bool:
        if OWNER_ID:
            ok = ctx.author.id == OWNER_ID
        else:
            ok = ctx.author.name == OWNER_USERNAME
        if not ok:
            raise commands.NotOwner("Owner only.")
        return True

    return commands.check(predicate)


# ---------- currency database ----------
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
    """Call inside `with db:` so it commits."""
    db.execute("INSERT OR IGNORE INTO balances VALUES (?, ?, 0)", (guild_id, user_id))
    db.execute(
        "UPDATE balances SET amount = MAX(amount + ?, 0) WHERE guild_id=? AND user_id=?",
        (delta, guild_id, user_id),
    )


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


# ---------- currency commands ----------
@bot.group(name="sob", invoke_without_command=True)
@commands.guild_only()
async def sob(ctx, member: discord.Member = None):
    """,sob [@user] -> show balance"""
    member = member or ctx.author
    bal = get_balance(ctx.guild.id, member.id)
    await ctx.send(f"{member.display_name} has **{bal}** {CURRENCY}.")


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
    """Owner only: ,sob emoji 😭 -> sets the reaction that earns currency"""
    with db:
        db.execute(
            "INSERT INTO settings VALUES (?, ?) ON CONFLICT(guild_id) DO UPDATE SET emoji=excluded.emoji",
            (ctx.guild.id, emoji),
        )
    await ctx.send(f"Reaction set to {emoji}. Getting it on your messages now earns 1 {CURRENCY}.")


@bot.command(aliases=["bal"])
@commands.guild_only()
async def balance(ctx, member: discord.Member = None):
    member = member or ctx.author
    bal = get_balance(ctx.guild.id, member.id)
    await ctx.send(f"{member.display_name} has **{bal}** {CURRENCY}.")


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
    rows = db.execute(
        "SELECT user_id, amount FROM balances WHERE guild_id=? AND amount>0 "
        "ORDER BY amount DESC LIMIT 10",
        (ctx.guild.id,),
    ).fetchall()
    if not rows:
        return await ctx.send(f"Nobody has any {CURRENCY} yet.")
    lines = [f"**{i}.** <@{uid}> — {amt} {CURRENCY}" for i, (uid, amt) in enumerate(rows, 1)]
    embed = discord.Embed(
        title=f"{CURRENCY} Leaderboard",
        description="\n".join(lines),
        color=discord.Color.gold(),
    )
    await ctx.send(embed=embed)


# ---------- match feature ----------
TAGLINES = [
    "Different paths, same destination.",
    "Opposites attract, chaos follows.",
    "Written in the stars. Or the RNG.",
    "Trouble looks good on you two.",
    "A dangerous kind of chemistry.",
]


def load_match_config() -> dict:
    if os.path.exists(MATCH_DATA_FILE):
        with open(MATCH_DATA_FILE, "r") as f:
            return json.load(f)
    return {}


def save_match_config(data: dict) -> None:
    with open(MATCH_DATA_FILE, "w") as f:
        json.dump(data, f, indent=2)


def build_match_embed(a: discord.Member, b: discord.Member) -> discord.Embed:
    # Same pair always gets the same score
    rng = random.Random(f"{min(a.id, b.id)}-{max(a.id, b.id)}")
    score = rng.randint(1, 100)
    tagline = rng.choice(TAGLINES)

    embed = discord.Embed(
        title="\u2764\ufe0f Match Results",
        description=(
            f"**{a.display_name}** and **{b.display_name}**\n"
            f"Compatibility: **{score}%**"
        ),
        color=RED,
    )
    embed.set_author(name=a.display_name, icon_url=a.display_avatar.url)
    embed.set_thumbnail(url=b.display_avatar.url)
    embed.add_field(name="\u2726  \u2726  \u2726", value=f"*{tagline}*", inline=False)
    embed.set_footer(text=f"{a.display_name} \u2764 {b.display_name}")
    return embed


class Match(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.config = load_match_config()  # {guild_id: {"male": id, "female": id}}
        self.last_match = {}  # guild_id -> (member_id_1, member_id_2, timestamp)

    # ---------- Owner setup ----------
    @commands.command(name="setgenderroles")
    @is_bot_owner()
    @commands.guild_only()
    async def set_gender_roles(self, ctx, male: discord.Role, female: discord.Role):
        """Owner only: ,setgenderroles @MaleRole @FemaleRole"""
        if male == female:
            return await ctx.send("The male and female roles must be different.")
        self.config[str(ctx.guild.id)] = {"male": male.id, "female": female.id}
        save_match_config(self.config)
        await ctx.send(f"Gender roles set: male = {male.mention}, female = {female.mention}")

    # ---------- Find a match ----------
    @commands.command(name="findmatch")
    @commands.guild_only()
    async def find_match(self, ctx):
        cfg = self.config.get(str(ctx.guild.id))
        if not cfg:
            return await ctx.send("Gender roles aren't set up yet. The bot owner needs to run `,setgenderroles`.")

        male_role = ctx.guild.get_role(cfg["male"])
        female_role = ctx.guild.get_role(cfg["female"])
        if not male_role or not female_role:
            return await ctx.send("One of the gender roles no longer exists. Run `,setgenderroles` again.")

        males = [m for m in male_role.members if not m.bot]
        females = [m for m in female_role.members if not m.bot]
        if not males or not females:
            return await ctx.send("I need at least one member in each role to make a match.")

        # Avoid matching someone with themselves if they hold both roles
        for _ in range(20):
            a, b = random.choice(males), random.choice(females)
            if a.id != b.id:
                break
        else:
            return await ctx.send("Couldn't find two different members to match.")

        self.last_match[ctx.guild.id] = (a.id, b.id, time.time())
        await ctx.send(embed=build_match_embed(a, b))

    # ---------- Ping the match ----------
    @commands.command(name="pingmatch")
    @commands.guild_only()
    async def ping_match(self, ctx):
        data = self.last_match.get(ctx.guild.id)
        if not data:
            return await ctx.send("No match yet. Run `,findmatch` first.")
        a_id, b_id, _ = data
        a, b = ctx.guild.get_member(a_id), ctx.guild.get_member(b_id)
        if not a or not b:
            return await ctx.send("One of the matched members left the server.")
        await ctx.send(
            f"\u2764\ufe0f {a.mention} and {b.mention}, you've been matched!",
            allowed_mentions=discord.AllowedMentions(users=True),
        )


# ---------- shared events ----------
@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.NotOwner):
        await ctx.send("Only the bot owner can use that.")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"Missing argument: `{error.param.name}`. Check the command usage.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send(f"Usage problem: {error}")
    elif isinstance(error, (commands.CommandNotFound, commands.NoPrivateMessage)):
        pass
    else:
        raise error


@bot.event
async def setup_hook():
    await bot.add_cog(Match(bot))


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")


bot.run(os.environ["DISCORD_TOKEN"])
