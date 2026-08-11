# Marketplace Telegram Watcher

Async watcher for eBay and Vinted listings with SQLite dedupe and Telegram posting.

## Install

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Configure

Copy `.env.example` to `.env` and fill in the values:

```dotenv
EBAY_CLIENT_ID=
EBAY_CLIENT_SECRET=
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
DB_PATH=items.db
EBAY_POLL_SECONDS=300
VINTED_POLL_SECONDS=300
POLL_JITTER_SECONDS=15
```

## Run

```powershell
.\venv\Scripts\Activate.ps1
python scheduler.py
```

## Test

```powershell
.\venv\Scripts\Activate.ps1
pytest tests/ -v
```
