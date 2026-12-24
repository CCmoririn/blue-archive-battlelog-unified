"""Admin-only, ID-scoped removal with revalidation and resumable tombstones."""
import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from gspread.exceptions import WorksheetNotFound
from gspread.utils import rowcol_to_a1
from battlelog_name_repair import by_id, cell
from battlelog_safety import data_path, file_lock
from battlelog_storage import parse_date, records_from_values


@dataclass
class Removal:
    raw: object
    output: object
    raw_rows: list
    output_rows: list
    fingerprint: str
    row: list
    remaining: int


def identity(row):
    return parse_date({"日付": cell(row, 0)}), cell(row, 2), cell(row, 11)


def tombstone(row, header):
    column = header.index("ID")
    return bool(cell(row, column)) and not any(v for i, v in enumerate(row) if i != column)


def one_match(rows, row_id, *, converted):
    matches = by_id(rows, header_index=int(converted)).get(row_id, [])
    if len(matches) != 1:
        raise ValueError("変換前と変換後で同じIDの行を一意に確認できません。手動確認が必要です。")
    return matches[0]


def get_sheets(target, season):
    return (target.sheet(target.input_env, f"変換前_{season}"),
            target.sheet(target.output_env, f"出力結果_{season}"))


def list_battles(target, season, query=""):
    season = target.season(season)
    with file_lock("sheets"):
        _, output = get_sheets(target, season)
        rows = output.get_all_values()
        by_id(rows, header_index=1)
        column = rows[1].index("ID")
        result = []
        for row in rows[2:]:
            row_id = cell(row, column)
            if not re.fullmatch(r"[0-9]{1,18}", row_id) or tombstone(row, rows[1]):
                continue
            if query and query not in (row_id, cell(row, 0)) and query not in cell(row, 0):
                continue
            result.append({"id": row_id, "date": cell(row, 0), "attack": row[3:9],
                           "defense": row[12:18], "result": cell(row, 2)})
        return sorted(result, key=lambda item: parse_date({"日付": item["date"]}), reverse=True)[:50]


def check_transfer(target, season, row_id, selected):
    # A legacy transfer sheet may be an independently owned table or formula view.
    # Never clear such a row without explicit knowledge of its origin.
    if target.input_env != "BATTLELOG_SHEET_ID":
        return
    client = target.client_factory()
    key = os.environ.get("GENERAL_TRANSFER_SHEET_ID") or os.environ.get(target.output_env)
    title = os.environ.get("GENERAL_TRANSFER_SHEET_NAME", "一般版から転送").format(season=season)
    try:
        transfer = client.open_by_key(key).worksheet(title)
    except WorksheetNotFound:
        return
    if not selected:
        return
    values = transfer.get_all_values()
    if len(values) < 2:
        return
    for row in records_from_values(values):
        if (str(row.get("ID", "")) == row_id and
            str(row.get("season") or row.get("シーズン") or season) == season and
            parse_date(row) == identity(selected)[0]):
            raise ValueError("転送シートにも同じ戦績があるため、元データの確認が必要です。")


def check_pending(target, season, row_id):
    # Never delete a row with a partially completed submission that may resume.
    import battlelog_journal as journal
    kind = "limited" if target.input_env == target.output_env else "general"
    if journal.enabled():
        values = journal.worksheet().get_all_values()
        if not values or values[0] != journal.HEADERS:
            raise ValueError("登録処理の履歴を確認できません。")
        records = [dict(zip(values[0], row + [""] * len(values[0]))) for row in values[1:]]
    else:
        path = data_path(".battlelog_runtime/submissions.sqlite3")
        if not path.is_file():
            return
        with sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            records = [dict(row) for row in connection.execute(
                "SELECT kind,season,state,row_id FROM submissions WHERE kind=? AND season=?", (kind,season))]
    for record in records:
        if (record.get("kind") == kind and record.get("season") == season and
                record.get("state") not in ("prepared", "complete") and
                str(record.get("row_id") or "") in ("", row_id)):
            raise ValueError("登録処理が完了していない戦績があります。状態確認から先に確認してください。")


def plan(target, season, row_id):
    check_pending(target, season, row_id)
    raw, output = get_sheets(target, season)
    rr, oo = raw.get_all_values(), output.get_all_values()
    ri, rv = one_match(rr, row_id, converted=False)
    oi, ov = one_match(oo, row_id, converted=True)
    rd, od = tombstone(rv, rr[1]), tombstone(ov, oo[1])
    if not rd and not od and identity(rv) != identity(ov):
        raise ValueError("変換前・変換後の日時または勝敗が一致しません。")
    selected = ov if not od else (rv if not rd else [])
    if selected and (identity(selected)[0] == datetime.min or
                     set(identity(selected)[1:]) != {"Win", "Lose"}):
        raise ValueError("戦績の日時・勝敗を確認してください。")
    check_transfer(target, season, row_id, selected)
    for sheet, rows, position, values, deleted in ((raw, rr, ri, rv, rd), (output, oo, oi, ov, od)):
        if not deleted:
            formulas = sheet.get_all_values(value_render_option="FORMULA")
            fi, fv = one_match(formulas, row_id, converted=sheet is output)
            # FORMULA mode can represent dates/numbers differently from display
            # mode; use it only to detect formulas, then re-read displayed values.
            latest_position, latest_value = one_match(sheet.get_all_values(), row_id, converted=sheet is output)
            if (fi != position or latest_position != position or latest_value != values or
                    any(str(v).startswith("=") for v in fv)):
                raise ValueError("対象行に数式があるか、確認中に内容が変わりました。")
    fingerprint = hashlib.sha256(json.dumps([target.input_env, season, row_id, rv, ov],
                                 ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return Removal(raw, output, rr, oo, fingerprint, selected, int(not rd)+int(not od))


def clear_request(sheet, rows, row_id, converted):
    position, row = one_match(rows, row_id, converted=converted)
    header = rows[1]
    if tombstone(row, header):
        return None
    width = max(len(header), len(row))
    values = [{} for _ in range(width)]
    values[header.index("ID")] = {"userEnteredValue": {"stringValue": row_id}}
    return {"updateCells": {"start": {"sheetId": sheet.id, "rowIndex": position-1, "columnIndex": 0},
                            "rows": [{"values": values}], "fields": "userEnteredValue"}}


def clear_row(sheet, rows, row_id, converted):
    position, row = one_match(rows, row_id, converted=converted)
    header = rows[1]
    if tombstone(row, header):
        return
    # Keep only the opaque ID. This prevents reuse after deleting the newest row.
    width = max(len(header), len(row))
    values = [""] * width
    values[header.index("ID")] = row_id
    sheet.update(f"A{position}:{rowcol_to_a1(position, width)}", [values], value_input_option="RAW")


def remove(target, season, row_id, fingerprint=None):
    if not re.fullmatch(r"[0-9]{1,18}", str(row_id)):
        raise ValueError("戦績IDを指定してください。")
    season = target.season(season)
    with file_lock("sheets"):
        current = plan(target, season, row_id)
        if fingerprint is None:
            return current
        if fingerprint != current.fingerprint:
            raise ValueError("確認後に戦績が変わりました。再度確認してください。")
        # Clear the original first so it cannot be converted again; if the second
        # write fails, the remaining row can be previewed and safely resumed.
        if target.input_env == target.output_env:
            # Amaneku raw/output share one spreadsheet and can be committed atomically.
            requests = [request for request in (
                clear_request(current.raw, current.raw_rows, row_id, False),
                clear_request(current.output, current.output_rows, row_id, True)) if request]
            if requests:
                current.raw.spreadsheet.batch_update({"requests": requests})
        else:
            clear_row(current.raw, current.raw_rows, row_id, False)
            clear_row(current.output, current.output_rows, row_id, True)
        checked = plan(target, season, row_id)
        if checked.remaining:
            raise RuntimeError("戦績の消去を確認できませんでした。")
        # Refresh both the active snapshot and its recovery fallback so a restart
        # or damaged primary cache cannot restore the deleted battle.
        rows = target.refresh(season)
        if any(str(row.get("ID")) == row_id and row.get("source") == "限定" for row in rows):
            raise RuntimeError("検索用データへの反映を確認できませんでした。")
        target.save(season, rows)
        return checked
