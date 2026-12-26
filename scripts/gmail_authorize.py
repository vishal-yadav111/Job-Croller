r"""One-time Gmail OAuth: opens your browser, then saves secrets/token.json for the backend.

Run from the repo root (after start.bat has installed the packages once):
    backend\.venv\Scripts\python scripts\gmail_authorize.py

Needs secrets/credentials.json: an OAuth client from Google Cloud Console, either
  * "Desktop app" (simplest: works on any local port), or
  * "Web application" with  http://localhost:8765/  listed under Authorized redirect URIs.
"""

import json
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

WEB_PORT = 8765  # a Web-application client only accepts redirect URIs registered in the console

kind = next(iter(json.loads(CREDENTIALS.read_text(encoding="utf-8"))), "")
if kind == "web":
    print(
        f"This is a 'Web application' OAuth client. Its Authorized redirect URIs must include exactly:\n"
        f"    http://localhost:{WEB_PORT}/\n"
        "(Google Cloud Console > APIs & Services > Credentials > your client). If Google shows\n"
        "'redirect_uri_mismatch', add it there, wait a minute, and run this again.\n"
    )
    port = WEB_PORT
elif kind == "installed":
    port = 0  # Desktop app: any free local port is allowed
else:
    sys.exit(f"{CREDENTIALS} is not an OAuth client file (expected a 'web' or 'installed' section).")

flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS), SCOPES)
# offline + consent guarantees a refresh token, so the worker can keep working without you.
creds = flow.run_local_server(port=port, access_type="offline", prompt="consent")
TOKEN.write_text(creds.to_json(), encoding="utf-8")
print(f"Saved {TOKEN}. Set GMAIL_SENDER_EMAIL in .env to the account you just approved, then restart (stop.bat, start.bat).")
