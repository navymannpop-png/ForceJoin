import hashlib
import re
import logging, os
from datetime import datetime, timedelta, timezone
from html import escape
from dotenv import load_dotenv
from supabase import create_client
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import TelegramError
from telegram.ext import Application, ChatMemberHandler, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("forcejoin")
BOT_TOKEN = os.environ["BOT_TOKEN"]
db = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
OWNER_IDS = {int(x) for x in os.getenv("OWNER_IDS", "").split(",") if x.strip().isdigit()}
PRESENT = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}

def get(table, **where):
    q = db.table(table).select("*")
    for k, v in where.items(): q = q.eq(k, v)
    return q.execute().data or []

def upsert(table, data, conflict):
    return db.table(table).upsert(data, on_conflict=conflict).execute().data or []

def settings(gid):
    found = get("fj_group_settings", group_id=gid)
    return found[0] if found else None

def targets(gid):
    rows = get("fj_target_chats", group_id=gid)
    return sorted(rows, key=lambda row: (row.get("slot") is None, row.get("slot") or 0, row.get("id") or 0))

def present(member):
    return member.status in PRESENT or (member.status == ChatMemberStatus.RESTRICTED and member.is_member)

async def member_of(bot, chat_id, uid):
    try: return present(await bot.get_chat_member(chat_id, uid))
    except TelegramError as e:
        log.warning("Membership check failed for %s in %s: %s", uid, chat_id, e)
        return False

async def missing(bot, gid, uid):
    result = []
    for target in targets(gid):
        if not await member_of(bot, target["target_chat_id"], uid): result.append(target)
    return result

def is_allowed_admin(uid):
    if not uid:
        return False
    if uid in OWNER_IDS:
        return True
    return bool(get("fj_admins", user_id=uid))

async def admin(bot, gid, uid):
    return is_allowed_admin(uid)

async def telegram_chat_admin(bot, gid, uid):
    try:
        m = await bot.get_chat_member(gid, uid)
        return m.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
    except TelegramError:
        return False

def mention(user):
    return f'<a href="tg://user?id={user.id}">{escape(user.full_name or "there")}</a>'

async def mute(bot, gid, uid):
    await bot.restrict_chat_member(gid, uid, ChatPermissions(can_send_messages=False),
                                   until_date=datetime.now(timezone.utc) + timedelta(days=365))

async def unmute(bot, gid, uid):
    await bot.restrict_chat_member(gid, uid, ChatPermissions.all_permissions())

def prompt(settings_row, user, missing_rows):
    template = settings_row.get("prompt_text") or (
        "Dear, {user}!\nPlease join the chat(s) below to continue sending message(s) in this chat!\n"
        "Then must press on 'Check & Unmute Me' button below!")
    names = ", ".join(escape(t["title"]) for t in missing_rows)
    return template.replace("{user}", mention(user)) + (f"\n\nStill missing: {names}" if names else "")

def markup(settings_row, target_rows, gid, uid):
    rows = []
    label = settings_row.get("join_button_text") or "Join Channel"
    for t in target_rows:
        if t.get("invite_url"): rows.append([InlineKeyboardButton(label, url=t["invite_url"])])
    rows.append([InlineKeyboardButton("Check & Unmute Me!", callback_data=f"verify:{gid}:{uid}")])
    return InlineKeyboardMarkup(rows)

async def complete(bot, gid, user, record=None):
    await unmute(bot, gid, user.id)
    upsert("fj_user_states", {"group_id":gid,"user_id":user.id,"verified":True,
           "updated_at":datetime.now(timezone.utc).isoformat()}, "group_id,user_id")
    if record is None:
        found = get("fj_verifications", group_id=gid, user_id=user.id)
        record = found[0] if found else None
    if record and record.get("active"):
        try:
            await bot.edit_message_text(f"{mention(user)}\n\n✅ <b>Verified &amp; Unmuted</b>",
                chat_id=gid, message_id=record["message_id"], parse_mode=ParseMode.HTML, reply_markup=None)
        except TelegramError as e: log.info("Prompt edit skipped: %s", e)
        upsert("fj_verifications", {"group_id":gid,"user_id":user.id,
               "message_id":record["message_id"],"active":False}, "group_id,user_id")

async def prompt_user(bot, gid, user, missing_rows):
    cfg = settings(gid)
    if not cfg or not cfg["enabled"] or not missing_rows: return
    await mute(bot, gid, user.id)
    upsert("fj_user_states", {"group_id":gid,"user_id":user.id,"verified":False,
           "updated_at":datetime.now(timezone.utc).isoformat()}, "group_id,user_id")
    old = get("fj_verifications", group_id=gid, user_id=user.id)
    text = prompt(cfg, user, missing_rows)
    keys = markup(cfg, targets(gid), gid, user.id)
    if old and old[0]["active"]:
        try:
            await bot.edit_message_text(text, chat_id=gid, message_id=old[0]["message_id"],
                                        parse_mode=ParseMode.HTML, reply_markup=keys)
            return
        except TelegramError: pass
    sent = await bot.send_message(gid, text, parse_mode=ParseMode.HTML, reply_markup=keys)
    upsert("fj_verifications", {"group_id":gid,"user_id":user.id,
           "message_id":sent.message_id,"active":True}, "group_id,user_id")

async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    # Telegram service notifications use the reserved service user ID 777000; never treat them as members.
    if not msg or not chat or not user or user.is_bot or user.id == 777000 or msg.sender_chat: return
    cfg = settings(chat.id)
    if not cfg or not cfg["enabled"] or await admin(context.bot, chat.id, user.id): return
    miss = await missing(context.bot, chat.id, user.id)
    if not miss:
        state = get("fj_user_states", group_id=chat.id, user_id=user.id)
        if state and not state[0]["verified"]: await complete(context.bot, chat.id, user)
        return
    try: await msg.delete()
    except TelegramError as e: log.warning("Delete failed: %s", e)
    await prompt_user(context.bot, chat.id, user, miss)

async def verify(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try: _, g, u = q.data.split(":"); gid, uid = int(g), int(u)
    except Exception:
        await q.answer("Invalid verification.", show_alert=True); return
    if q.from_user.id != uid:
        await q.answer("This button is not for you.", show_alert=True); return
    miss = await missing(context.bot, gid, uid)
    if miss:
        await q.answer("Please join all required chats first.", show_alert=True)
        cfg = settings(gid)
        if cfg:
            try: await q.edit_message_text(prompt(cfg, q.from_user, miss), parse_mode=ParseMode.HTML,
                         reply_markup=markup(cfg, targets(gid), gid, uid))
            except TelegramError: pass
        return
    await complete(context.bot, gid, q.from_user)
    await q.answer("Verified! You are unmuted.")

async def on_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    change = update.chat_member
    if not change: return
    target_id, user = change.chat.id, change.new_chat_member.user
    if user.is_bot: return
    for link in get("fj_target_chats", target_chat_id=target_id):
        gid = link["group_id"]; cfg = settings(gid)
        if not cfg or not cfg["enabled"]: continue
        miss = await missing(context.bot, gid, user.id)
        state = get("fj_user_states", group_id=gid, user_id=user.id)
        if not miss:
            if state and not state[0]["verified"]: await complete(context.bot, gid, user)
        elif state and state[0]["verified"]:
            await prompt_user(context.bot, gid, user, miss)

async def start(update, context):
    if not is_allowed_admin(update.effective_user.id if update.effective_user else None): return
    await update.effective_message.reply_text("ForceJoin is running. In your enforcement group send /Setupg1. Then, inside each required channel/group, send /addg1-1, /addg1-2, etc. Finally send /startforceg1 in the enforcement group. I must be an admin in every chat.")

async def help_cmd(update, context):
    if not is_allowed_admin(update.effective_user.id if update.effective_user else None): return
    await update.effective_message.reply_text(
        "Simple setup:\n"
        "1) In the enforcement group: /Setupg1\n"
        "2) In each required channel/group: /addg1-1, /addg1-2, etc.\n"
        "3) In the enforcement group: /startforceg1\n"
        "Stop it with /stopforceg1. Use g2, g3, etc. for other enforcement groups.\n\n"
        "I must be an admin in the enforcement group and every target chat.\n"
        "Legacy commands remain available: /setup, /addchat, /listchats, /status.")


def alias_group(alias):
    rows = get("fj_group_aliases", alias=alias)
    return rows[0]["group_id"] if rows else None

async def numbered_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or not msg.text or not is_allowed_admin(update.effective_user.id if update.effective_user else None):
        return
    raw = msg.text.strip().split()[0]
    sm = re.fullmatch(r"/setupg(\d+)(?:@\w+)?", raw, re.IGNORECASE)
    am = re.fullmatch(r"/addg(\d+)-(\d+)(?:@\w+)?", raw, re.IGNORECASE)
    onm = re.fullmatch(r"/startforceg(\d+)(?:@\w+)?", raw, re.IGNORECASE)
    offm = re.fullmatch(r"/stopforceg(\d+)(?:@\w+)?", raw, re.IGNORECASE)

    if sm:
        alias = "g" + sm.group(1)
        if chat.type not in ("group", "supergroup"):
            await msg.reply_text("Run /SetupgN inside the group where members should be muted and unmuted.")
            return
        if not update.effective_user or not await telegram_chat_admin(context.bot, chat.id, update.effective_user.id):
            await msg.reply_text("You must also be a Telegram admin in this enforcement group.")
            return
        existing = get("fj_group_aliases", alias=alias)
        if existing and int(existing[0]["group_id"]) != chat.id:
            await msg.reply_text(f"{alias} is already assigned to another enforcement group. Choose another number.")
            return
        upsert("fj_group_settings", {"group_id": chat.id, "enabled": False}, "group_id")
        upsert("fj_group_aliases", {"alias": alias, "group_id": chat.id}, "alias")
        await msg.reply_text(
            f"✅ {alias} is linked to this enforcement group. ForceJoin is OFF.\n"
            f"Now send /add{alias}-1 and /add{alias}-2 inside each required channel/group.\n"
            f"Then use /startforce{alias} to enable it."
        )
        return

    if am:
        alias, slot = "g" + am.group(1), int(am.group(2))
        gid = alias_group(alias)
        if gid is None:
            await msg.reply_text(f"{alias} is not set up yet. Run /Setup{alias} in the enforcement group first.")
            return

        # In the bot's private chat, an allowlisted admin can add a channel by its numeric chat ID.
        # Example: /addg1-1 -1001234567890
        if chat.type == "private":
            # This handler is a MessageHandler, not a CommandHandler; context.args is None.
            command_args = msg.text.strip().split()[1:]
            if len(command_args) != 1 or not command_args[0].lstrip("-").isdigit():
                await msg.reply_text(f"Usage: /add{alias}-{slot} CHANNEL_ID\nExample: /add{alias}-{slot} -1001234567890")
                return
            try:
                target_id = int(command_args[0])
                target = await context.bot.get_chat(target_id)
                if target.type not in ("channel", "group", "supergroup"):
                    await msg.reply_text("That ID is not a Telegram channel or group.")
                    return
                bot_member = await context.bot.get_chat_member(target.id, context.bot.id)
                if bot_member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
                    await msg.reply_text("I must be an admin in that channel/group before you add it.")
                    return
                invite_url = target.invite_link or (f"https://t.me/{target.username}" if target.username else None)
                if not invite_url:
                    invite_url = await context.bot.export_chat_invite_link(target.id)
                title = target.title or str(target.id)
                db.table("fj_target_chats").delete().eq("group_id", gid).eq("slot", slot).execute()
                upsert("fj_target_chats", {
                    "group_id": gid, "slot": slot, "target_chat_id": target.id, "title": title,
                    "username": target.username, "invite_url": invite_url
                }, "group_id,target_chat_id")
                await msg.reply_text(f"✅ Added {title} ({target.id}) as {alias} target #{slot} for enforcement group {gid}.")
            except (TelegramError, ValueError) as e:
                log.warning("Private numbered target setup failed for %s: %s", command_args[0] if command_args else "", e)
                await msg.reply_text("❌ I couldn't add that chat. Check the channel ID and make sure I am an admin with permission to create invite links.")
            return

        if chat.type not in ("group", "supergroup", "channel"):
            await msg.reply_text("Use this command in a target group/channel, or send it to me privately with the channel ID.")
            return
        try:
            bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
            if bot_member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
                await msg.reply_text("Make me an admin in this target chat first, then resend the command.")
                return
            if chat.type in ("group", "supergroup"):
                if not update.effective_user or not await telegram_chat_admin(context.bot, chat.id, update.effective_user.id):
                    await msg.reply_text("You must also be a Telegram admin in this target group.")
                    return
            target = await context.bot.get_chat(chat.id)
            invite_url = target.invite_link or (f"https://t.me/{target.username}" if target.username else None)
            if not invite_url:
                invite_url = await context.bot.export_chat_invite_link(target.id)
            title = target.title or str(target.id)
            db.table("fj_target_chats").delete().eq("group_id", gid).eq("slot", slot).execute()
            upsert("fj_target_chats", {
                "group_id": gid, "slot": slot, "target_chat_id": target.id, "title": title,
                "username": target.username, "invite_url": invite_url
            }, "group_id,target_chat_id")
            await context.bot.send_message(chat.id, f"✅ Added this chat as {alias} target #{slot} for enforcement group {gid}.")
        except TelegramError as e:
            log.warning("Numbered target setup failed for %s: %s", chat.id, e)
            await context.bot.send_message(chat.id, "I couldn't add this chat. Check that I am an admin and can create invite links, then resend the command.")
        return
    if onm or offm:
        alias = "g" + (onm or offm).group(1)
        gid = alias_group(alias)
        if gid is None:
            await msg.reply_text(f"{alias} is not set up yet. Run /Setup{alias} first.")
            return
        if chat.type not in ("group", "supergroup") or chat.id != gid:
            await msg.reply_text(f"Run this command inside the enforcement group assigned to {alias}.")
            return
        if not update.effective_user or not await telegram_chat_admin(context.bot, gid, update.effective_user.id):
            await msg.reply_text("You must also be a Telegram admin in this enforcement group.")
            return
        enabled = bool(onm)
        if enabled and not targets(gid):
            await msg.reply_text(f"No target chats are configured for {alias}. Add at least one with /add{alias}-1 first.")
            return
        db.table("fj_group_settings").update({"enabled": enabled}).eq("group_id", gid).execute()
        await msg.reply_text(f"✅ ForceJoin {alias} is now {'ON' if enabled else 'OFF'}.")

async def require_admin(update, context):
    chat, user = update.effective_chat, update.effective_user
    if not is_allowed_admin(user.id if user else None):
        return False
    if chat.type not in ("group", "supergroup"):
        await update.effective_message.reply_text("Run this command in the main group."); return False
    if not await telegram_chat_admin(context.bot, chat.id, user.id):
        await update.effective_message.reply_text("You must also be a Telegram admin in this group."); return False
    upsert("fj_group_settings", {"group_id":chat.id}, "group_id")
    return True

async def setup(update, context):
    if not await require_admin(update, context): return
    gid = update.effective_chat.id
    db.table("fj_group_settings").update({"enabled":True}).eq("group_id", gid).execute()
    # Negative user IDs are reserved for private setup links; real Telegram user IDs are positive.
    upsert("fj_user_states", {"group_id":gid, "user_id":-update.effective_user.id,
        "verified":True, "updated_at":datetime.now(timezone.utc).isoformat()}, "group_id,user_id")
    await update.effective_message.reply_text(
        "✅ Main group set up and ForceJoin enabled.\n\n"
        "Now open my private chat and send /addchannel, then forward a post from the channel. "
        "Repeat for each required channel. I must already be an admin in each channel.")

async def setmain(update, context):
    await setup(update, context)

async def addchat(update, context):
    if not await require_admin(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Usage: /addchat @channel1 @channel2"); return
    added, failed = [], []
    for raw in context.args:
        try:
            target = await context.bot.get_chat(int(raw) if raw.lstrip("-").isdigit() else raw)
            url = target.invite_link or (f"https://t.me/{target.username}" if target.username else None)
            if not url:
                try: url = await context.bot.export_chat_invite_link(target.id)
                except TelegramError: pass
            if not url:
                failed.append(f"{raw}: no invite link (grant invite-link permission)")
                continue
            upsert("fj_target_chats", {"group_id":update.effective_chat.id,"target_chat_id":target.id,
                "title":target.title or target.full_name or str(target.id),"username":target.username,
                "invite_url":url}, "group_id,target_chat_id")
            added.append(target.title or target.full_name or str(target.id))
        except (TelegramError, ValueError) as e:
            failed.append(f"{raw}: {e}")
    if added:
        db.table("fj_group_settings").update({"enabled":True}).eq("group_id", update.effective_chat.id).execute()
    result = ("✅ Added: " + ", ".join(added) if added else "No chats added.")
    if failed: result += "\n⚠️ Could not add: " + "; ".join(failed)
    result += "\nMake sure I am an admin in every added chat."
    await update.effective_message.reply_text(result)


async def addchannel_start(update, context):
    uid = update.effective_user.id if update.effective_user else None
    if not is_allowed_admin(uid): return
    links = get("fj_user_states", user_id=-uid)
    if not links:
        await update.effective_message.reply_text("First run /setup in each main group you want to configure.")
        return
    group_ids = list(dict.fromkeys(row["group_id"] for row in links))
    requested = None
    if context.args:
        try:
            requested = int(context.args[0])
        except ValueError:
            await update.effective_message.reply_text("Usage: /addchannel [group_id]")
            return
        if requested not in group_ids:
            await update.effective_message.reply_text("That group is not linked to your account. Run /setup in that group first.")
            return
    elif len(group_ids) > 1:
        choices = "\n".join(str(gid) for gid in group_ids)
        await update.effective_message.reply_text(
            "You have set up multiple groups. Choose which group this channel belongs to:\n"
            + choices + "\nExample: /addchannel -1001234567890"
        )
        return
    else:
        requested = group_ids[0]
    upsert("fj_user_states", {"group_id":requested, "user_id":-uid, "verified":False,
        "updated_at":datetime.now(timezone.utc).isoformat()}, "group_id,user_id")
    await update.effective_message.reply_text(
        f"Adding a required channel to group {requested}. Please forward an actual post from that channel here "
        "(Telegram Forward, not copy/paste). Make sure I am already an admin in that channel. "
        "Repeat /addchannel for each channel; include the group ID if you manage multiple groups."
    )

async def on_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or user.is_bot or not is_allowed_admin(user.id):
        return
    links = get("fj_user_states", user_id=-user.id)
    pending = [row for row in links if row.get("verified") is False]
    if not pending:
        return
    if len(pending) > 1:
        await msg.reply_text("You have pending setup requests for multiple groups. Send /addchannel [group_id] to choose the group first.")
        return
    link = pending[0]
    origin = getattr(msg, "forward_origin", None)
    if not origin or getattr(origin, "type", None) != "channel":
        await msg.reply_text("I couldn't detect a channel. Please forward a real post using Telegram's Forward option.")
        return
    source_chat = origin.chat
    try:
        target = await context.bot.get_chat(source_chat.id)
        bot_member = await context.bot.get_chat_member(target.id, context.bot.id)
        if bot_member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            await msg.reply_text("I am not an admin in that channel yet. Add me as an admin, then send /addchannel [group_id] and forward the post again.")
            return
        invite_url = target.invite_link or (f"https://t.me/{target.username}" if target.username else None)
        if not invite_url:
            try:
                invite_url = await context.bot.export_chat_invite_link(target.id)
            except TelegramError:
                invite_url = None
        if not invite_url:
            await msg.reply_text("I found the channel, but couldn't get an invite link. Give me permission to invite users in that channel, then send /addchannel [group_id] and forward again.")
            return
        gid = link["group_id"]
        title = target.title or str(target.id)
        upsert("fj_target_chats", {"group_id":gid, "target_chat_id":target.id,
            "title":title, "username":target.username, "invite_url":invite_url}, "group_id,target_chat_id")
        upsert("fj_user_states", {"group_id":gid, "user_id":-user.id, "verified":True,
            "updated_at":datetime.now(timezone.utc).isoformat()}, "group_id,user_id")
        await msg.reply_text(f"✅ Added {title} to group {gid}. Send /addchannel [group_id] to add another channel.")
    except TelegramError as e:
        log.warning("Forwarded channel setup failed: %s", e)
        await msg.reply_text("I couldn't access that channel. Confirm I am an admin there, then send /addchannel [group_id] and forward a post again.")

async def removechat(update, context):
    if not await require_admin(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Usage: /removechat chat_id_or_username"); return
    raw = context.args[0].lstrip("@")
    found = next((t for t in targets(update.effective_chat.id)
        if str(t["target_chat_id"]) == raw or (t.get("username") or "").lower() == raw.lower()), None)
    if not found:
        await update.effective_message.reply_text("Chat not found."); return
    db.table("fj_target_chats").delete().eq("id", found["id"]).execute()
    await update.effective_message.reply_text(f"Removed {found['title']}.")

async def listchats(update, context):
    if not await require_admin(update, context): return
    ts = targets(update.effective_chat.id)
    await update.effective_message.reply_text("Required chats:\n" + ("\n".join(
        f"• {t['title']} ({t['target_chat_id']})" for t in ts) if ts else "None configured."))

async def toggle(update, context, enabled):
    if not await require_admin(update, context): return
    db.table("fj_group_settings").update({"enabled":enabled}).eq("group_id", update.effective_chat.id).execute()
    await update.effective_message.reply_text("ForceJoin " + ("enabled." if enabled else "disabled."))

async def forcejoin(update, context): await toggle(update, context, True)
async def disableforcejoin(update, context): await toggle(update, context, False)

async def setmessage(update, context):
    if not await require_admin(update, context): return
    value = update.effective_message.text.partition(" ")[2].strip()
    if not value or "{user}" not in value:
        await update.effective_message.reply_text("Include {user} for the clickable user mention."); return
    db.table("fj_group_settings").update({"prompt_text":value}).eq("group_id", update.effective_chat.id).execute()
    await update.effective_message.reply_text("Prompt updated.")

async def setbuttons(update, context):
    if not await require_admin(update, context): return
    value = " ".join(context.args).strip()
    if not value:
        await update.effective_message.reply_text("Usage: /setbuttons Join Channel"); return
    db.table("fj_group_settings").update({"join_button_text":value}).eq("group_id", update.effective_chat.id).execute()
    await update.effective_message.reply_text("Join button label updated.")

async def status(update, context):
    if not await require_admin(update, context): return
    cfg = settings(update.effective_chat.id)
    await update.effective_message.reply_text(
        f"ForceJoin: {'ON' if cfg and cfg['enabled'] else 'OFF'}\n"
        f"Required chats: {len(targets(update.effective_chat.id))}\nGroup ID: {update.effective_chat.id}")


async def addadmin_cmd(update, context):
    user = update.effective_user
    if not user or user.id not in OWNER_IDS: return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /addadmin USER_ID")
        return
    uid = int(context.args[0])
    if uid <= 0:
        await update.effective_message.reply_text("Enter a valid positive Telegram user ID.")
        return
    if uid in OWNER_IDS or get("fj_admins", user_id=uid):
        await update.effective_message.reply_text("That user is already an admin.")
        return
    db.table("fj_admins").insert({"user_id": uid, "added_by": user.id}).execute()
    await update.effective_message.reply_text(f"✅ Admin {uid} added.")

async def removeadmin_cmd(update, context):
    user = update.effective_user
    if not user or user.id not in OWNER_IDS: return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /removeadmin USER_ID")
        return
    uid = int(context.args[0])
    if uid in OWNER_IDS:
        await update.effective_message.reply_text("The bot owner cannot be removed.")
        return
    db.table("fj_admins").delete().eq("user_id", uid).execute()
    await update.effective_message.reply_text(f"✅ Admin {uid} removed (if they were listed).")

async def adminslist_cmd(update, context):
    user = update.effective_user
    if not user or not is_allowed_admin(user.id): return
    rows = get("fj_admins")
    ids = sorted(set(OWNER_IDS) | {int(row["user_id"]) for row in rows})
    await update.effective_message.reply_text("Authorized admin IDs:\n" + ("\n".join(str(uid) for uid in ids) if ids else "No admins configured."))

async def remove_all_cmd(update, context):
    user = update.effective_user
    if not user or user.id not in OWNER_IDS:
        return
    if not context.args or context.args[0].lower() != "confirm":
        await update.effective_message.reply_text(
            "⚠️ This will erase ALL ForceJoin setup: every g1/g2 group alias, target chat, "
            "group setting, verification record, user state, and added admin. "
            "Your OWNER_IDS owner access will remain.\n"
            "To permanently reset the bot, send /remove confirm."
        )
        return
    try:
        # Best-effort unmute users recorded as not yet verified before deleting their state.
        group_rows = get("fj_group_settings")
        for group_row in group_rows:
            gid = int(group_row["group_id"])
            for state_row in get("fj_user_states", group_id=gid):
                uid = int(state_row["user_id"])
                if uid > 0 and not state_row.get("verified", False):
                    try:
                        await unmute(context.bot, gid, uid)
                    except TelegramError as e:
                        log.warning("Could not unmute %s in %s during reset: %s", uid, gid, e)
        # Remove child records first, then group settings and admin allowlist.
        db.table("fj_verifications").delete().neq("group_id", 0).execute()
        db.table("fj_user_states").delete().neq("group_id", 0).execute()
        db.table("fj_target_chats").delete().neq("group_id", 0).execute()
        db.table("fj_group_aliases").delete().neq("alias", "").execute()
        db.table("fj_group_settings").delete().neq("group_id", 0).execute()
        db.table("fj_admins").delete().neq("user_id", 0).execute()
    except Exception:
        log.exception("Full ForceJoin reset failed")
        await update.effective_message.reply_text("❌ Reset failed. Some data may remain; check the service logs.")
        return
    await update.effective_message.reply_text(
        "✅ ForceJoin has been reset. All g1/g2 setups, target chats, settings, verification data, "
        "and added admins have been removed. Only OWNER_IDS owner access remains. Start again with /Setupg1."
    )


async def main():
    import asyncio
    from aiohttp import web

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("addadmin", addadmin_cmd))
    app.add_handler(CommandHandler("removeadmin", removeadmin_cmd))
    app.add_handler(CommandHandler("adminslist", adminslist_cmd))
    app.add_handler(CommandHandler("remove", remove_all_cmd))
    app.add_handler(CommandHandler("addchannel", addchannel_start))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, on_private_message))
    app.add_handler(MessageHandler(
        filters.TEXT & filters.Regex(r"(?i)^/(?:setupg\d+|addg\d+-\d+|startforceg\d+|stopforceg\d+)(?:@\w+)?(?:\s|$)"),
        numbered_command
    ))
    for name, fn in [("setup",setup),("setmain",setmain),("addchat",addchat),("removechat",removechat),
        ("listchats",listchats),("forcejoin",forcejoin),("disableforcejoin",disableforcejoin),
        ("setmessage",setmessage),("setbuttons",setbuttons),("status",status)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(ChatMemberHandler(on_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(verify, pattern=r"^verify:"))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.COMMAND, on_message))

    webhook_secret = hashlib.sha256(os.environ["WEBHOOK_SECRET"].encode("utf-8")).hexdigest()
    public_url = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
    webhook_url = public_url + "/telegram"

    async def health(_request):
        return web.json_response({"status": "ok", "service": "forcejoin"})

    async def telegram_webhook(request):
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != webhook_secret:
            raise web.HTTPUnauthorized(text="Invalid webhook secret")
        try:
            payload = await request.json()
            update = Update.de_json(payload, app.bot)
            await app.update_queue.put(update)
        except Exception:
            log.exception("Failed to accept Telegram update")
            raise web.HTTPBadRequest(text="Invalid Telegram update")
        return web.Response(text="ok")

    server = web.Application()
    server.router.add_get("/healthz", health)
    server.router.add_post("/telegram", telegram_webhook)
    runner = web.AppRunner(server)
    await app.initialize()
    await app.start()
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000")))
    await site.start()
    await app.bot.set_webhook(
        url=webhook_url,
        allowed_updates=Update.ALL_TYPES,
        secret_token=webhook_secret,
        drop_pending_updates=False,
    )
    log.info("ForceJoin webhook service listening on %s", webhook_url)
    try:
        await asyncio.Event().wait()
    finally:
        await app.bot.delete_webhook()
        await runner.cleanup()
        await app.stop()
        await app.shutdown()

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
