# MongoDB Telegram Link Join Bot

## Workflow

1. Edit **only `config.py`**.
2. Start the bot.
3. `/start` → bot says to send links.
4. Send any message containing Telegram links.
5. Every unique link is stored in MongoDB.
6. `/login` → phone → OTP → 2FA password if enabled.
7. Telegram user session is saved locally as `user_account.session`.
8. `/join` → MongoDB pending links are processed **one by one**.
9. `/status` shows MongoDB counts.

## Supported links

- `https://t.me/username`
- `https://t.me/+invitehash`
- `https://t.me/joinchat/invitehash`
- `https://t.me/addlist/...`

Expired/invalid links are marked `expired`, already joined links are `already`, join requests are `requested`, and errors are `failed`.

## config.py

```python
API_ID = 12345678
API_HASH = "..."
BOT_TOKEN = "..."
OWNER_ID = 123456789
MONGO_URI = "mongodb+srv://..."
MONGO_DB = "telegram_join_bot"
JOIN_DELAY = 4
```

## Install

```bash
pip install -r requirements.txt
python main.py
```

## Persistent storage

Keep `user_account.session` on persistent storage. It is a sensitive Telegram login session. Never share it.

MongoDB stores links and their status. The session itself is not stored in MongoDB.

## Security

Only `OWNER_ID` can control the bot. Never share BOT_TOKEN, Telegram OTP, 2FA password, or the `.session` file.

The bot uses Telegram's normal join/request APIs and does not bypass approval, bans, captchas, privacy restrictions, or Telegram rate limits.


## Join worker fix
- Expired/invalid links are skipped immediately without the 120-second delay.
- Every processed link sends an owner notification with account ID, URL, status and reason.
- Progress is reported after every link.
- Unexpected per-link exceptions are caught so one bad link does not stop the worker.
