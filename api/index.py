"""Vercel entrypoint: every route is rewritten here (see vercel.json).

Vercel only runs code while it answers a request, so there's no background worker:
waiting clicks are added up whenever someone looks at the numbers.
"""

import os

os.environ.setdefault("RUN_WORKER", "false")
os.environ.setdefault("DRAIN_ON_READ", "true")
# Vercel sets this header itself, over anything the visitor sent.
os.environ.setdefault("CLIENT_IP_HEADER", "x-vercel-forwarded-for")
# The demo is open to everyone: keep it small, and don't keep strangers' links forever.
os.environ.setdefault("CREATE_LIMIT", "10")
os.environ.setdefault("CREATE_PER_DAY", "300")
os.environ.setdefault("LINK_DAYS", "30")
if host := os.environ.get("VERCEL_PROJECT_PRODUCTION_URL"):
    os.environ.setdefault("PUBLIC_BASE_URL", f"https://{host}")

from app.main import app  # noqa: E402

__all__ = ["app"]
