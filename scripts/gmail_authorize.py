r"""One-time Gmail OAuth: opens your browser, then saves secrets/token.json for the backend.

Run from the repo root (after start.bat has installed the packages once):
    backend\.venv\Scripts\python scripts\gmail_authorize.py

Needs secrets/credentials.json (OAuth client of type "Desktop app" from Google Cloud Console).
"""

import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [  # must match GMAIL_SCOPES in backend/app/core/config.py
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]
ROOT = Path(__file__).resolve().parent.parent
CREDENTIALS = ROOT / "secrets" / "credentials.json"
TOKEN = ROOT / "secrets" / "token.json"

if not CREDENTIALS.exists():
    sys.exit(f"Missing {CREDENTIALS}. Download your OAuth client JSON (Desktop app) and save it there.")

flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS), SCOPES)
# offline + consent guarantees a refresh token, so the worker can keep working without you.
creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
TOKEN.write_text(creds.to_json(), encoding="utf-8")
print(f"Saved {TOKEN}. Set GMAIL_SENDER_EMAIL in .env to the account you just approved, then restart (stop.bat, start.bat).")
