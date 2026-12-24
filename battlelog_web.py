"""Upload and confirmation boundaries; image bytes exist only for processing and preview."""

import base64
import importlib
import logging
import unicodedata

from flask import redirect, render_template, request, url_for

from battlelog_gas import run_conversion, wait_for_input
from battlelog_safety import OutputNotReady, file_lock, read_upload, validate_season
from battlelog_submission import SubmissionPending, issue_token, submit

log = logging.getLogger(__name__)


def upload_image(current, seasons, kind, processor_module):
    if request.method == "GET":
        return render_template("upload.html", SEASON_LIST=seasons, CURRENT_SEASON=current)
    file = request.files.get("image_file")
    if not file or not file.filename:
        return "画像ファイルが選択されていません。", 400
    try:
        season = validate_season(request.form.get("season"), seasons, current)
        content, mime = read_upload(file)
    except ValueError as error:
        return str(error), 400
    finally:
        # Werkzeug may spool multipart data temporarily; close it before OCR.
        file.close()
    try:
        # Keep serialized OCR, with identical decoded pixels and JPEG crops.
        with file_lock("ocr"):
            processor = importlib.import_module(processor_module)
            row_data = list(processor.process_image(content, season=season))
            row_data[1] = row_data[10] = ""
        # No upload URL or image file exists. Only this no-store response has
        # a preview for the user who uploaded the file.
        preview = "data:" + mime + ";base64," + base64.b64encode(content).decode("ascii")
        del content
        token = issue_token(kind, season)
        labels = ["日付", None, "攻撃結果"] + [f"攻撃キャラ{i}" for i in range(1, 7)]
        labels += ["（空白）", None, "防衛結果"] + [f"防衛キャラ{i}" for i in range(1, 7)]
        return render_template("confirm.html", row_data=row_data, labels=labels,
                               SEASON_LIST=seasons, CURRENT_SEASON=season,
                               confirmation_token=token,
                               preview_image_url=preview)
    except Exception:
        log.exception("Image processing failed")
        return render_template("complete.html", message="画像を読み取れませんでした。画像を確認して、もう一度お試しください。"), 422


def confirm_upload(current, seasons, kind, insert, fetch, append, complete_endpoint):
    try:
        season = validate_season(request.form.get("season"), seasons, current)
        fields = [unicodedata.normalize("NFKC", request.form.get(f"field{i}", "")) for i in range(18)]
        # Ignore player names even when an old confirmation form posts them.
        fields[1] = fields[10] = ""
        submit(request.form.get("confirmation_token"), kind, season, fields,
               insert=insert, fetch=fetch, append=append,
               ready=(lambda season, row_id: wait_for_input(season, row_id)) if kind == "general" else None,
               convert=(lambda season: None) if kind == "limited" else (lambda season: run_conversion(season, limited=False)))
        return redirect(url_for(complete_endpoint))
    except ValueError as error:
        return render_template("complete.html", message=str(error)), 400
    except SubmissionPending as error:
        log.exception("Submission needs reconciliation")
        return render_template("complete.html", message=str(error)), 503
    except OutputNotReady as error:
        return render_template("complete.html", message=str(error)), 503
    except Exception:
        log.exception("Submission cache reconciliation failed")
        return render_template("complete.html", message="登録内容の確認中に問題が発生しました。同じ内容を再投稿せず、管理者にお問い合わせください。"), 503
