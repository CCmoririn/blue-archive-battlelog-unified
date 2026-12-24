import sys
import os
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
if os.environ.get("BATTLELOG_SKIP_DOTENV") != "1":
    load_dotenv(ROOT / ".env")


sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "Blue_Archive_Battlelog_collect")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "Blue_Archive_Battlelog_collect_public")))

from Blue_Archive_Battlelog_collect_public.app import app as general_app
from flask import Flask
from werkzeug.middleware.dispatcher import DispatcherMiddleware

application = general_app
if os.getenv("BATTLELOG_ADMIN_SHEET_ID") and os.getenv("BATTLELOG_ADMIN_SESSION_KEY"):
    from battlelog_amaneku import private_prefix
    from battlelog_circle_login import create_circle_app

    LIMITED_PREFIX = private_prefix()
    application = DispatcherMiddleware(general_app, {LIMITED_PREFIX: create_circle_app(LIMITED_PREFIX)})

if __name__ == "__main__":
    from werkzeug.serving import run_simple
    run_simple('127.0.0.1', int(os.environ.get("PORT", "5000")), application)
