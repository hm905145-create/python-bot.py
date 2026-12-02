import os
import sqlite3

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

# Owner identification.
# Best: set OWNER_ID to the owner's numeric Discord user ID (env var or edit below).
# Fallback (only used while OWNER_ID is 0): match on the account username.
_owner = os.environ.get("OWNER_ID", "").strip()   # accepts a numeric ID OR a username
OWNER_ID = int(_owner) if _owner.isdigit() else 0
OWNER_USERNAME = _owner if _owner and not _owner.isdigit() else "drinksblood."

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
async def on_ready():
    print(f"Logged in as {bot.user}")


bot.run(os.environ["DISCORD_TOKEN"])



bot.run(os.environ["DISCORD_TOKEN"])
import os
token = os.getenv("DISCORD_TOKEN")
if not token:
    raise RuntimeError("DISCORD_TOKEN is not set")
bot.run(token)