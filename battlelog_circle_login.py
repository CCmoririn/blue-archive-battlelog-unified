"""Cookie authentication isolated from the administrator session."""
import hashlib
import hmac
import os
import secrets
import threading
import time
from datetime import timedelta

from flask import Flask, abort, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from battlelog_admin_store import store
from battlelog_safety import configure_app


def create_circle_app(prefix):
    from Blue_Archive_Battlelog_collect.app_limited import limited

    app = Flask("amaneku", static_folder=None, template_folder=None)
    configure_app(app)
    app.secret_key = hmac.digest(os.environ["BATTLELOG_ADMIN_SESSION_KEY"].encode(), b"amaneku-cookie", "sha256")
    app.config.update(SESSION_COOKIE_NAME="amaneku", SESSION_COOKIE_PATH=prefix,
                      SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", SESSION_REFRESH_EACH_REQUEST=False,
                      PERMANENT_SESSION_LIFETIME=timedelta(days=14))
    app.register_blueprint(limited, url_prefix="/")
    attempts = {}
    lock = threading.Lock()

    @app.before_request
    def protect_circle():
        try:
            password_hash = store.read()["state"].get("amaneku_password")
        except Exception:
            abort(503)
        if not password_hash or request.endpoint is None:
            abort(404)
        g.password_hash = password_hash
        g.circle_tag = hashlib.sha256(password_hash.encode()).hexdigest()
        if request.method == "POST" and request.endpoint not in ("limited.api_search", "limited.api_template_detail"):
            token = request.form.get("circle_csrf", "")
            if not token or not hmac.compare_digest(token.encode(), session.get("circle_csrf", "").encode()):
                abort(400)
        if request.endpoint != "login" and session.get("circle_auth") != g.circle_tag:
            if request.method == "GET" and request.endpoint not in ("limited.static", "limited.uploaded_file"):
                return redirect(url_for("login"))
            abort(401)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        error, status = None, 200
        if request.method == "POST":
            address = request.remote_addr
            now = time.monotonic()
            with lock:
                for key in list(attempts):
                    if now - attempts[key][0] > 900:
                        del attempts[key]
                start, count = attempts.get(address, (now, 0))
                if count >= 10:
                    return render_template("circle_login.html", error="15分ほど待ってからお試しください。"), 429
                attempts[address] = (start, count + 1)
            password = request.form.get("password", "")
            if len(password) <= 256 and check_password_hash(g.password_hash, password):
                with lock:
                    attempts.pop(address, None)
                session.clear()
                session.permanent = True
                session["circle_auth"] = g.circle_tag
                session["circle_csrf"] = secrets.token_urlsafe(32)
                return redirect(url_for("limited.index"))
            error, status = "パスワードを確認してください。", 401
        session.setdefault("circle_csrf", secrets.token_urlsafe(32))
        return render_template("circle_login.html", error=error), status

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.after_request
    def private_headers(response):
        response.headers.update({"X-Robots-Tag": "noindex, nofollow, noarchive",
                                 "Referrer-Policy": "no-referrer", "Cache-Control": "private, no-store",
                                 "X-Frame-Options": "DENY"})
        return response

    return app
