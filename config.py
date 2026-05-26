import os

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = os.environ.get("CHAT_ID", "")
CHECK_INTERVAL_SECONDS = int(os.environ.get("CHECK_INTERVAL_SECONDS", "10800"))
MAX_PRICE_PER_SQM = int(os.environ.get("MAX_PRICE_PER_SQM", "3000"))