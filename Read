# Discord Sob + Match Bot

A Discord bot (discord.py) that combines a reaction-based currency ("sob") with a random match feature.

## Features
- **Currency:** getting the chosen emoji reacted on your messages earns 1 sob (once per reactor per message).
- **Match:** pick a random member from a male role and a female role and show a "Match Results" embed.

## Commands (prefix `,`)

| Command | Who | Description |
|---|---|---|
| `,sob [@user]` / `,bal` | Everyone | Show balance |
| `,give @user amount` | Everyone | Transfer sob from your balance |
| `,lb` / `,top` | Everyone | Leaderboard |
| `,findmatch` | Everyone | Random match embed |
| `,pingmatch` | Everyone | Ping the last matched pair |
| `,sob give @user amount` | Owner | Create sob for a user |
| `,sob remove @user [amount]` | Owner | Remove sob (all if no amount) |
| `,sob emoji <emoji>` | Owner | Set the earning reaction |
| `,setgenderroles @Male @Female` | Owner | Set roles used by `,findmatch` |

## Setup
1. Install Python 3.10+ and run `pip install -r requirements.txt`.
2. In the [Discord Developer Portal](https://discord.com/developers/applications), enable **Message Content Intent** and **Server Members Intent** on your bot.
3. Copy `.env.example` to `.env` and fill in your bot token and your numeric Discord user ID (Developer Mode → right-click yourself → Copy User ID).
4. Run `python bot.py`.

## Security
Never commit your token. `.env`, the database and the match config are in `.gitignore`. If a token is ever exposed, reset it in the Developer Portal.
