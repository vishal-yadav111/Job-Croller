"""Start the API:  python backend/run_api.py  (start.bat does this for you).

Uses a selector event loop on Windows (needed by psycopg 3) and listens on 127.0.0.1 only.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn  # noqa: E402

from app.core.aio import run  # noqa: E402

if __name__ == "__main__":
    config = uvicorn.Config(
        "app.main:app",
        host="127.0.0.1",
        port=int(os.environ.get("API_PORT", "8000")),
        log_level="info",
        proxy_headers=False,
    )
    run(uvicorn.Server(config).serve())
