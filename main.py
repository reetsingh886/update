import asyncio
import re
import os
from pathlib import Path
from urllib.parse import urlparse

from pymongo import MongoClient
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    UserAlreadyParticipantError,
    RPCError,
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PhoneNumberInvalidError,
    PasswordHashInvalidError,
)
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.tl.functions.chatlists import CheckChatlistInviteRequest, JoinChatlistInviteRequest
from telethon.tl.types import Channel

from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

from config import API_ID, API_HASH, BOT_TOKEN, OWNER_ID, MONGO_URI, MONGO_DB, JOIN_DELAY

# ---------------- MongoDB ----------------

mongo = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
db = mongo[MONGO_DB]
links_col = db["links"]
sessions_col = db["sessions"]
stats_col = db["stats"]

links_col.create_index("url", unique=True)
sessions_col.create_index("user_id", unique=True)

# ---------------- Login state ----------------

login = {
    "phone": None,
    "phone_code_hash": None,
    "waiting_code": False,
    "waiting_password": False,
}

client = None
join_task = None


def owner(update: Update):
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def deny(update):
    if update.effective_message:
        await update.effective_message.reply_text("⛔ Access denied.")


def clean_link(text):
    return text.strip().rstrip(".,!?;:)]}>")


def extract_links(text):
    if not text:
        return []
    found = re.findall(
        r"https?://(?:www\.)?(?:t\.me|telegram\.me)/[^\s<>()]+",
        text,
        flags=re.I,
    )
    return list(dict.fromkeys(clean_link(x) for x in found))


def parse_link(url):
    p = urlparse(url)
    host = p.netloc.lower().replace("www.", "")
    if host not in ("t.me", "telegram.me"):
        return None, None

    path = p.path.strip("/")
    if path.startswith("joinchat/"):
        return "invite", path[len("joinchat/"):]
    if path.startswith("+"):
        return "invite", path[1:]
    if path.startswith("addlist/"):
        return "addlist", path[len("addlist/"):]
    if path:
        return "public", path.split("/")[0]
    return None, None


async def ensure_client():
    global client

    if client is None:
        client = TelegramClient(
            "user_account",
            API_ID,
            API_HASH,
        )

    if not client.is_connected():
        await client.connect()

    return client


async def logged_in():
    c = await ensure_client()
    return await c.is_user_authorized()


# ---------------- Bot commands ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner(update):
        return await deny(update)

    await update.message.reply_text(
        "🤖 <b>Mongo Link Join Bot</b>\n\n"
        "🔗 Bot started.\n"
        "Ab mujhe Telegram send links — I will save them to MongoDB.\n\n"
        "Commands:\n"
        "/join — saved links ko logged-in session se one by one join karega\n"
        "/links — saved links count\n"
        "/clear — saved links clear\n"
        "/login — Telegram session login\n"
        "/status — join statistics\n"
        "/stop — joining stop\n\n"
        "⚠️ Sirf apne authorized Telegram account/session ka use karo.",
        parse_mode="HTML",
    )


async def links_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner(update):
        return await deny(update)

    count = links_col.count_documents({})
    await update.message.reply_text(f"🔗 in MongoDB <b>{count}</b> unique links saved hain.", parse_mode="HTML")


async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner(update):
        return await deny(update)

    result = links_col.delete_many({})
    await update.message.reply_text(f"🗑️ {result.deleted_count} links from MongoDB delete kar diye.")


async def login_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner(update):
        return await deny(update)

    if await logged_in():
        me = await client.get_me()
        await update.message.reply_text(
            f"✅ Already logged in.\n\n🆔 ID: <code>{me.id}</code>\n"
            f"👤 @{me.username or '—'}",
            parse_mode="HTML",
        )
        return

    login.update(phone=None, phone_code_hash=None, waiting_code=False, waiting_password=False)
    await update.message.reply_text(
        "📱 Telegram Send your phone number.\nExample: <code>+919876543210</code>",
        parse_mode="HTML",
    )


async def account_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner(update):
        return await deny(update)

    if not await logged_in():
        return await update.message.reply_text("❌ Not logged in. /login use karo.")

    me = await client.get_me()
    sessions_col.update_one(
        {"user_id": me.id},
        {"$set": {"user_id": me.id, "username": me.username, "phone": me.phone}},
        upsert=True,
    )

    await update.message.reply_text(
        "👤 <b>sᴇssɪᴏɴ ᴀᴄᴄᴏᴜɴᴛ</b>\n\n"
        f"🆔 ID: <code>{me.id}</code>\n"
        f"Username: @{me.username or '—'}\n"
        f"Phone: <code>+{me.phone}</code>\n"
        "💾 Session: <code>user_account.session</code>",
        parse_mode="HTML",
    )


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global join_task

    if not owner(update):
        return await deny(update)

    if join_task and not join_task.done():
        join_task.cancel()
        await update.message.reply_text("🛑 Joining stopped.")
    else:
        await update.message.reply_text("ℹ️ Joining process nahi chal raha.")


# ---------------- Link receiving ----------------

async def receive_links(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner(update) or not update.message:
        return

    # Login stages get priority over link parsing.
    text = (update.message.text or "").strip()

    if login["waiting_password"]:
        try:
            await ensure_client()
            await client.sign_in(password=text)
            login["waiting_password"] = False

            me = await client.get_me()
            sessions_col.update_one(
                {"user_id": me.id},
                {"$set": {"user_id": me.id, "username": me.username, "phone": me.phone}},
                upsert=True,
            )

            await update.message.reply_text(
                f"✅ <b>2-STEP ʟᴏɢɪɴ sᴜᴄᴄᴇss</b>\n\n"
                f"🆔 ID: <code>{me.id}</code>\n"
                "💾 Session saved.\n\n"
                "Ab /join use karke MongoDB ke saved links join sakte ho.",
                parse_mode="HTML",
            )
        except PasswordHashInvalidError:
            await update.message.reply_text("❌ Wrong 2-step password. Try again.")
        except RPCError as e:
            await update.message.reply_text(f"❌ 2FA error: {e}")
        return

    if login["waiting_code"]:
        try:
            await ensure_client()
            await client.sign_in(
                login["phone"],
                text.replace(" ", ""),
                phone_code_hash=login["phone_code_hash"],
            )
            login["waiting_code"] = False

            me = await client.get_me()
            sessions_col.update_one(
                {"user_id": me.id},
                {"$set": {"user_id": me.id, "username": me.username, "phone": me.phone}},
                upsert=True,
            )

            await update.message.reply_text(
                f"✅ <b>ʟᴏɢɪɴ sᴜᴄᴄᴇss</b>\n\n"
                f"🆔 ID: <code>{me.id}</code>\n"
                "💾 Session saved.\n\n"
                "Use /join to start.",
                parse_mode="HTML",
            )
        except SessionPasswordNeededError:
            login["waiting_code"] = False
            login["waiting_password"] = True
            await update.message.reply_text("🔐 2-Step Verification enabled. Send the password.")
        except (PhoneCodeInvalidError, PhoneCodeExpiredError):
            login["waiting_code"] = False
            await update.message.reply_text("❌ OTP invalid/expired. /login se dobara start karo.")
        except RPCError as e:
            await update.message.reply_text(f"❌ Login error: {e}")
        return

    # Phone stage
    if login["phone"] is None and re.fullmatch(r"\+?[0-9][0-9\s-]{6,20}", text):
        try:
            await ensure_client()
            phone = re.sub(r"[\s-]", "", text)
            sent = await client.send_code_request(phone)

            login["phone"] = phone
            login["phone_code_hash"] = sent.phone_code_hash
            login["waiting_code"] = True

            await update.message.reply_text("📨 OTP sent. Ab Send the OTP.")
        except PhoneNumberInvalidError:
            await update.message.reply_text("❌ Invalid phone number.")
        except RPCError as e:
            await update.message.reply_text(f"❌ Telegram error: {e}")
        return

    # Normal link storage
    links = extract_links(text)

    if not links:
        return

    added = 0
    existing = 0

    for url in links:
        try:
            links_col.insert_one({
                "url": url,
                "status": "pending",
                "added_by": OWNER_ID,
            })
            added += 1
        except Exception:
            existing += 1

    total = links_col.count_documents({})

    await update.message.reply_text(
        "💾 <b>ʟɪɴᴋs sᴀᴠᴇᴅ</b>\n\n"
        f"➕ New: <b>{added}</b>\n"
        f"♻️ Already saved: <b>{existing}</b>\n"
        f"🔗 Total MongoDB links: <b>{total}</b>\n\n"
        "Use /join to process them one-by-one.",
        parse_mode="HTML",
    )


# ---------------- Joining ----------------

async def join_one(url):
    kind, value = parse_link(url)

    if not kind:
        return "skipped", "invalid link"

    try:
        if kind == "invite":
            try:
                await client(ImportChatInviteRequest(value))
                return "joined", "joined"
            except InviteRequestSentError:
                return "requested", "request sent"
            except UserAlreadyParticipantError:
                return "already", "already joined"

        if kind == "addlist":
            info = await client(CheckChatlistInviteRequest(slug=value))
            peers = list(getattr(info, "peers", []) or [])

            if not peers:
                return "skipped", "empty chatlist"

            await client(
                JoinChatlistInviteRequest(
                    slug=value,
                    peers=peers,
                )
            )
            return "joined", f"chatlist ({len(peers)} chats)"

        entity = await client.get_entity(value)

        if isinstance(entity, Channel):
            try:
                await client(JoinChannelRequest(entity))
                return "joined", "joined"
            except UserAlreadyParticipantError:
                return "already", "already joined"

        return "already", "already accessible"

    except (InviteHashExpiredError, InviteHashInvalidError):
        return "expired", "expired/invalid"

    except FloodWaitError as e:
        return "failed", f"FloodWait {e.seconds}s - skipped"

    except RPCError as e:
        return "failed", str(e)[:120]

    except Exception as e:
        return "failed", f"{type(e).__name__}: {e}"


async def do_join(chat_id, application):
    global join_task

    if not await logged_in():
        await application.bot.send_message(chat_id, "❌ Session login nahi hai. /login first.")
        return

    docs = list(
        links_col.find({"status": {"$in": ["pending", "failed"]}}).sort("_id", 1)
    )

    if not docs:
        await application.bot.send_message(chat_id, "ℹ️ MongoDB mein koi pending link nahi hai.")
        return

    me = await client.get_me()
    account_text = f"{me.first_name or ''} @{me.username or '—'} | ID {me.id}"

    counters = {
        "joined": 0,
        "requested": 0,
        "already": 0,
        "skipped": 0,
        "expired": 0,
        "failed": 0,
    }

    await application.bot.send_message(
        chat_id,
        f"🚀 <b>ᴊᴏɪɴɪɴɢ sᴛᴀʀᴛᴇᴅ</b>\n\n"
        f"👤 Account: <code>{account_text}</code>\n"
        f"🔗 Pending links: <b>{len(docs)}</b>\n"
        "Ek-ek link process hoga.",
        parse_mode="HTML",
    )

    for index, doc in enumerate(docs, 1):
        url = doc["url"]

        try:
            status, reason = await join_one(url)
        except FloodWaitError as e:
            # Do not kill the worker on a flood wait. Record it and continue.
            status, reason = "failed", f"FloodWait {e.seconds}s"
        except Exception as e:
            status, reason = "failed", f"{type(e).__name__}: {e}"

        counters[status] = counters.get(status, 0) + 1

        links_col.update_one(
            {"_id": doc["_id"]},
            {
                "$set": {
                    "status": status,
                    "reason": reason,
                    "processed_by": OWNER_ID,
                    "processed_account_id": me.id,
                    "processed_at": __import__("datetime").datetime.utcnow(),
                }
            },
        )

        # Owner gets a per-link result, so the worker never appears "stuck".
        result_icon = {
            "joined": "✅",
            "requested": "📨",
            "already": "↩️",
            "expired": "⌛",
            "skipped": "⏭️",
            "failed": "❌",
        }.get(status, "ℹ️")

        await application.bot.send_message(
            OWNER_ID,
            f"{result_icon} <b>Link {index}/{len(docs)}</b>\n\n"
            f"👤 Account ID: <code>{me.id}</code>\n"
            f"🔗 <code>{url}</code>\n"
            f"📌 Status: <b>{status}</b>\n"
            f"📝 Reason: <code>{reason}</code>",
            parse_mode="HTML",
        )

        # Progress is sent after EVERY link, not only every 10 links.
        await application.bot.send_message(
            chat_id,
            "📊 <b>ᴊᴏɪɴ ᴘʀᴏɢʀᴇss</b>\n\n"
            f"Processing: <b>{index}/{len(docs)}</b>\n"
            f"✅ Joined: <b>{counters['joined']}</b>\n"
            f"📨 Requests: <b>{counters['requested']}</b>\n"
            f"↩️ Already: <b>{counters['already']}</b>\n"
            f"⏭️ Skipped: <b>{counters['skipped']}</b>\n"
            f"⌛ Expired: <b>{counters['expired']}</b>\n"
            f"❌ Failed: <b>{counters['failed']}</b>\n\n"
            f"Last: <code>{reason}</code>",
            parse_mode="HTML",
        )

        # Invalid/expired links are skipped immediately.
        # The configured delay is applied only to real join attempts.
        if status not in ("expired", "skipped"):
            await asyncio.sleep(JOIN_DELAY)

    stats_col.insert_one({
        **counters,
        "total": len(docs),
        "finished_at": __import__("datetime").datetime.utcnow(),
        "user_id": me.id,
    })

    await application.bot.send_message(
        chat_id,
        "✅ <b>ᴊᴏɪɴɪɴɢ ꜰɪɴɪsʜᴇᴅ</b>\n\n"
        f"👤 Account ID: <code>{me.id}</code>\n"
        f"🔗 Total: <b>{len(docs)}</b>\n"
        f"✅ Joined: <b>{counters['joined']}</b>\n"
        f"📨 Requests: <b>{counters['requested']}</b>\n"
        f"↩️ Already: <b>{counters['already']}</b>\n"
        f"⏭️ Skipped: <b>{counters['skipped']}</b>\n"
        f"⌛ Expired: <b>{counters['expired']}</b>\n"
        f"❌ Failed: <b>{counters['failed']}</b>",
        parse_mode="HTML",
    )

    await application.bot.send_message(
        OWNER_ID,
        "🏁 <b>ᴊᴏɪɴ ᴡᴏʀᴋᴇʀ ꜰɪɴɪsʜᴇᴅ</b>\n\n"
        f"👤 Account ID: <code>{me.id}</code>\n"
        f"🔗 Total: <b>{len(docs)}</b>\n"
        f"✅ Joined: <b>{counters['joined']}</b>\n"
        f"📨 Requests: <b>{counters['requested']}</b>\n"
        f"↩️ Already: <b>{counters['already']}</b>\n"
        f"⏭️ Skipped: <b>{counters['skipped']}</b>\n"
        f"⌛ Expired: <b>{counters['expired']}</b>\n"
        f"❌ Failed: <b>{counters['failed']}</b>",
        parse_mode="HTML",
    )


async def join_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global join_task

    if not owner(update):
        return await deny(update)

    if join_task and not join_task.done():
        return await update.message.reply_text("⚠️ Joining already running.")

    join_task = asyncio.create_task(
        do_join(update.effective_chat.id, context.application)
    )

    await update.message.reply_text("⏳ Join worker started. Progress updates will arrive.")


# ---------------- Status ----------------

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner(update):
        return await deny(update)

    total = links_col.count_documents({})
    pending = links_col.count_documents({"status": "pending"})
    joined = links_col.count_documents({"status": "joined"})
    requested = links_col.count_documents({"status": "requested"})
    already = links_col.count_documents({"status": "already"})
    expired = links_col.count_documents({"status": "expired"})
    failed = links_col.count_documents({"status": "failed"})
    skipped = links_col.count_documents({"status": "skipped"})

    account = "Not logged in"
    if await logged_in():
        me = await client.get_me()
        account = f"{me.first_name or ''} @{me.username or '—'} | ID {me.id}"

    await update.message.reply_text(
        "📊 <b>ᴍᴏɴɢᴏ sᴛᴀᴛᴜs</b>\n\n"
        f"👤 Account: <code>{account}</code>\n\n"
        f"🔗 Total links: <b>{total}</b>\n"
        f"⏳ Pending: <b>{pending}</b>\n"
        f"✅ Joined: <b>{joined}</b>\n"
        f"📨 Requests: <b>{requested}</b>\n"
        f"↩️ Already: <b>{already}</b>\n"
        f"⌛ Expired: <b>{expired}</b>\n"
        f"⏭️ Skipped: <b>{skipped}</b>\n"
        f"❌ Failed: <b>{failed}</b>",
        parse_mode="HTML",
    )


async def post_init(application):
    await ensure_client()


async def post_shutdown(application):
    if client and client.is_connected():
        await client.disconnect()
    mongo.close()


def main():
    if not API_ID or not API_HASH:
        raise RuntimeError("Edit API_ID/API_HASH in config.py")
    if not BOT_TOKEN:
        raise RuntimeError("Edit BOT_TOKEN in config.py")
    if not OWNER_ID:
        raise RuntimeError("Edit OWNER_ID in config.py")
    if not MONGO_URI or "USERNAME:PASSWORD" in MONGO_URI:
        raise RuntimeError("Edit MONGO_URI in config.py")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("login", login_cmd))
    app.add_handler(CommandHandler("join", join_cmd))
    app.add_handler(CommandHandler("links", links_cmd))
    app.add_handler(CommandHandler("clear", clear_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("account", account_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            receive_links,
        )
    )

    print("Mongo Link Join Bot started.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
