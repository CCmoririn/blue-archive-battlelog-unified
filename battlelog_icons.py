"""Serve fixed battle status icons from the application instead of external hosts."""

from flask import has_request_context, url_for


STATUS_ICON_FILES = {
    "攻撃側": "ken.png",
    "防衛側": "tate.png",
    "勝ち": "win.png",
    "負け": "lose.png",
}


def status_icon_url(key, static_endpoint="static"):
    filename = STATUS_ICON_FILES.get(key)
    if filename is None:
        return None
    filename = "icons/" + filename
    if has_request_context():
        return url_for(static_endpoint, filename=filename)
    return "/static/" + filename
