"""Correct individual character cells using the original submission as evidence."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import logging
import os
import unicodedata

from battlelog_safety import file_lock
from battlelog_storage import parse_date


log = logging.getLogger(__name__)
SLOTS = {
    3: ("A1", "A1"), 4: ("A2", "A2"), 5: ("A3", "A3"), 6: ("A4", "A4"),
    7: ("SP1", "ASP1"), 8: ("SP2", "ASP2"),
    12: ("D1", "D1"), 13: ("D2", "D2"), 14: ("D3", "D3"), 15: ("D4", "D4"),
    16: ("SP1", "DSP1"), 17: ("SP2", "DSP2"),
}


def normalize(value):
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def cell(row, column):
    return row[column] if column < len(row) else ""


def by_id(rows, *, header_index):
    if len(rows) < 2 or rows[1].count("ID") != 1:
        raise ValueError("シートのID列を確認してください。")
    headers = rows[1]
    column = headers.index("ID")
    if column < 18 or any(cell(headers, slot) != names[header_index]
                         for slot, names in SLOTS.items()):
        raise ValueError("シートのキャラ名の列を確認してください。")
    result = defaultdict(list)
    for position, row in enumerate(rows[2:], 3):
        result[normalize(cell(row, column))].append((position, row))
    return result


@dataclass(frozen=True)
class Change:
    row_id: str
    slot: str
    address: str
    old: str
    row: int
    column: int


@dataclass
class Plan:
    changes: list
    corrected: int
    skipped: int
    fingerprint: str
    replacement: str

    @property
    def battle_count(self):
        return len({change.row_id for change in self.changes})


def plan_names(input_rows, output_rows, season, original, incorrect, replacement, kind):
    source = by_id(input_rows, header_index=0)
    output = by_id(output_rows, header_index=1)
    changes = []
    corrected = skipped = 0
    for row_id, originals in source.items():
        matching = [slot for _, row in originals for slot in SLOTS
                    if normalize(cell(row, slot)) == original
                    and (SLOTS[slot][1].endswith(("SP1", "SP2"))) == (kind == "SPECIAL")]
        if not matching:
            continue
        matches = output.get(row_id, [])
        if not row_id or len(originals) != 1 or len(matches) != 1:
            skipped += len(matching)
            continue
        position, current = matches[0]
        raw = originals[0][1]
        raw_date = parse_date({"日付": cell(raw, 0)})
        current_date = parse_date({"日付": cell(current, 0)})
        if raw_date == datetime.min or raw_date != current_date or any(
            cell(raw, i) != cell(current, i) for i in (2, 11)
        ):
            skipped += len(matching)
            continue
        for slot in matching:
            value = cell(current, slot)
            if value == replacement:
                corrected += 1
            elif normalize(value) == incorrect:
                changes.append(Change(row_id, SLOTS[slot][1], f"{chr(65 + slot)}{position}", value, position, slot))
            else:
                skipped += 1
    fingerprint = hashlib.sha256(json.dumps([
        season, original, incorrect, replacement, kind, corrected, skipped,
        sorted((change.row_id, change.slot, change.old) for change in changes),
    ], ensure_ascii=False).encode()).hexdigest()
    return Plan(changes, corrected, skipped, fingerprint, replacement)


def repair_names(sheet_store, admin_store, season, original, incorrect, replacement, fingerprint=None):
    original, incorrect, replacement_key = map(normalize, (original, incorrect, replacement))
    if any(not value or len(value) > 120 for value in (original, incorrect, replacement_key)):
        raise ValueError("変換前・現在の出力・正しいキャラ名を120文字以内で入力してください。")
    if incorrect == replacement_key:
        raise ValueError("現在の出力と正しいキャラ名には、異なる名前を指定してください。")
    if not season:
        raise ValueError("シーズンを選択してください。")
    season = sheet_store.season(season)
    with file_lock("sheets"):
        available = [char for char in admin_store.characters() if normalize(char["name"]) == replacement_key]
        if len(available) != 1:
            raise ValueError("正しいキャラ名をキャラ管理で登録し、登録した名前を入力してください。")
        character = available[0]
        replacement = character["name"]
        if replacement not in admin_store.sheet(
            os.environ.get("OUTPUT_SHEET_ID"), "辞書"
        ).col_values(1):
            raise ValueError("正しいキャラ名が変換辞書にありません。キャラ管理で辞書を更新してください。")
        raw_sheet = sheet_store.sheet(sheet_store.input_env, f"変換前_{season}")
        output_sheet = sheet_store.sheet(sheet_store.output_env, f"出力結果_{season}")
        plan = plan_names(raw_sheet.get_all_values(), output_sheet.get_all_values(),
                          season, original, incorrect, replacement, character["kind"])
        plan.fingerprint = hashlib.sha256((sheet_store.output_env + plan.fingerprint).encode()).hexdigest()
        if fingerprint is None:
            return plan, False
        if fingerprint != plan.fingerprint:
            raise ValueError("確認後に対象が変わりました。対象を確認し直してください。")
        if not plan.changes and not plan.corrected:
            raise ValueError("補正できる箇所がありません。")
        if plan.changes:
            current = by_id(output_sheet.get_all_values(value_render_option="FORMULA"), header_index=1)
            for change in plan.changes:
                matches = current.get(change.row_id, [])
                if (len(matches) != 1 or matches[0][0] != change.row or
                        cell(matches[0][1], change.column) != change.old or change.old.startswith("=")):
                    raise ValueError("出力セルに数式があるか、確認後に値が変わりました。")
            output_sheet.batch_update([
                {"range": change.address, "values": [[replacement]]} for change in plan.changes
            ], value_input_option="RAW")
        try:
            sheet_store.refresh(season)
        except Exception:
            log.exception("Name correction saved but search cache refresh failed (season=%s)", season)
            return plan, False
        return plan, True
