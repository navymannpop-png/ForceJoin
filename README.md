# ForceJoin Telegram Bot

A Telegram force-subscribe bot for groups. It supports any number of required channels/groups, removes messages from non-members, restricts them in the main group, and provides manual and automatic verification.

## Features
- Any number of required target chats, with a dynamic Join Chat button for each.
- Deletes messages from non-members and restricts them in the main group.
- Clickable mention for users with or without a public username.
- Manual Check & Unmute Me verification and automatic unmute after target membership updates.
- One active verification prompt per user and main group.
- Admin commands, Supabase persistence, and Render Background Worker deployment.

## Telegram permissions
Add the bot as an administrator in the main group with Delete messages and Restrict members permissions. Add it as an administrator in every target group/channel too; Telegram requires this for reliable membership checks and chat_member updates. Enable invite-link permission if the bot needs to create an invite URL for a private target.

## Supabase setup
Run the complete `schema.sql` file once in the Supabase SQL Editor for project `eliqzsquysruhlevafue`. The bot uses the service-role key server-side only. Never commit or share that key.

## Render deployment
Create a Background Worker from this repository and use the included `render.yaml`. Set these environment variables in Render:
- `BOT_TOKEN` — token from BotFather.
- `SUPABASE_SERVICE_ROLE_KEY` — Supabase Project Settings → API service-role key.
- `SUPABASE_URL` is already configured in `render.yaml`.
- `OWNER_IDS` is optional, comma-separated Telegram user IDs exempt from enforcement.

Never put real credentials in GitHub. `.env.example` is only a template.

## Initial setup
1. Add the bot as admin in the main group and each required target chat.
2. In the main group run `/setmain`.
3. Add targets using `/addchat @channelusername` or `/addchat -1001234567890`.
4. Check `/listchats`, then run `/forcejoin`.

## Admin commands
| Command | Purpose |
|---|---|
| `/setmain` | Register current group |
| `/addchat @username_or_chat_id` | Add a required chat |
| `/removechat chat_id_or_username` | Remove a required chat |
| `/listchats` | List required chats |
| `/forcejoin` | Enable enforcement |
| `/disableforcejoin` | Disable enforcement |
| `/setmessage text {user}` | Customize prompt; `{user}` is clickable mention |
| `/setbuttons Join Chat` | Customize join button label |
| `/status` | Show configuration |
| `/help` | Show help |

## Notes
- Main-group administrators are exempt by default.
- Automatic re-enforcement after a member leaves a target relies on Telegram delivering a `chat_member` update; the bot also checks membership on every new main-group message.
- The bot cannot delete or restrict messages unless it has the required main-group permissions.
- Run `schema.sql` before starting the worker.

## Local development
Copy `.env.example` to `.env`, fill in credentials, then run:

```bash
python -m venv .venv
pip install -r requirements.txt
python bot.py
```