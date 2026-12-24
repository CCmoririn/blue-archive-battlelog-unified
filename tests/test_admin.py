"""Offline management regressions: authentication, reservations and recoverable writes."""
import copy
import io
import itertools
import json
import os
import re
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "Blue_Archive_Battlelog_collect_public"), str(ROOT / "Blue_Archive_Battlelog_collect")]
os.environ["BATTLELOG_SKIP_DOTENV"] = "1"

from werkzeug.security import generate_password_hash
from gspread.exceptions import WorksheetNotFound

from battlelog_admin_store import AdminStore, Conflict, HEADERS, TAB, character_hash, effective_settings, initial_settings
from battlelog_notices import NOTICES_TAB, NOTICE_HEADERS

_SHEET_IDS = itertools.count(1)


class Sheet:
    def __init__(self, title, values=None, books=None):
        self.title, self.values, self.books = title, copy.deepcopy(values or []), books
        self.id, self.col_count = next(_SHEET_IDS), 26
        self.formats = [[{} for value in row] for row in self.values]

    def get_all_values(self, **kwargs):
        rows = []
        for raw in self.values:
            row = [("TRUE" if v else "FALSE") if isinstance(v, bool) else str(v) if isinstance(v, (int, float)) else v for v in raw]
            while row and row[-1] == "":
                row.pop()
            rows.append(row)
        while rows and not rows[-1]:
            rows.pop()
        width = max(map(len, rows), default=0)
        return [row + [""] * (width - len(row)) for row in rows]

    def append_row(self, row, **kwargs):
        self.values.append(list(row))
        self.formats.append([{} for value in row])

    def get(self, cell_range):
        if self.values and self.values[0] and str(self.values[0][0]).startswith("=IMPORTRANGE"):
            title = re.search(r'変換前_s\d+', self.values[0][0])[0]
            return self.books["input"].worksheet(title).get(cell_range)
        return copy.deepcopy(self.values[:2])

    def update(self, cell_range, rows, **kwargs):
        first = int(re.search(r"\d+", cell_range)[0]) - 1
        while len(self.values) < first + len(rows):
            self.values.append([])
        self.values[first:first + len(rows)] = copy.deepcopy(rows)

    def row_values(self, row):
        return self.values[row - 1]

    def col_values(self, column):
        return [r[column - 1] if len(r) >= column else "" for r in self.values]

    def acell(self, cell, **kwargs):
        return SimpleNamespace(value=self.values[0][0] if self.values else "")


class Book:
    def __init__(self, books):
        self.sheets, self.books = {}, books

    def worksheet(self, title):
        if title not in self.sheets:
            raise WorksheetNotFound(title)
        self.sheets[title].spreadsheet = self
        return self.sheets[title]

    def add_worksheet(self, title, **kwargs):
        if title in self.sheets:
            raise AssertionError("Duplicate sheet creation")
        self.sheets[title] = Sheet(title, books=self.books)
        return self.worksheet(title)

    def fetch_sheet_metadata(self, params):
        title, cell_range = params["ranges"].split("!")
        sheet = self.worksheet(title.strip("'"))
        row = int(re.search(r"\d+", cell_range)[0]) - 1
        from battlelog_characters import entered
        cells = []
        for col, value in enumerate(sheet.values[row]):
            extra = sheet.formats[row][col] if row < len(sheet.formats) and col < len(sheet.formats[row]) else {}
            cells.append({**copy.deepcopy(extra), "userEnteredValue": {"formulaValue": value} if isinstance(value, str) and value.startswith("=") else entered(value)})
        return {"sheets": [{"data": [{"rowData": [{"values": cells}]}]}]}

    def batch_update(self, body):
        def target(sid):
            return next(sheet for sheet in self.sheets.values() if sheet.id == sid)
        def ensure(sheet, row, col):
            while len(sheet.values) <= row:
                sheet.values.append([])
            while len(sheet.formats) <= row:
                sheet.formats.append([])
            while len(sheet.values[row]) <= col:
                sheet.values[row].append("")
            while len(sheet.formats[row]) <= col:
                sheet.formats[row].append({})
        for request in body["requests"]:
            kind, data = next(iter(request.items()))
            if kind == "updateCells":
                start = data["start"]
                sheet = target(start["sheetId"])
                for i, row in enumerate(data["rows"]):
                    for j, cell in enumerate(row["values"]):
                        r, c = start["rowIndex"] + i, start["columnIndex"] + j
                        ensure(sheet, r, c)
                        value = cell.get("userEnteredValue", {})
                        sheet.values[r][c] = next(iter(value.values()), "")
                        if data["fields"] != "userEnteredValue":
                            sheet.formats[r][c] = {k:v for k,v in cell.items() if k != "userEnteredValue"}
            elif kind == "sortRange":
                area = data["range"]
                sheet = target(area["sheetId"])
                column = data["sortSpecs"][0]["dimensionIndex"]
                begin, end = area["startRowIndex"], area["endRowIndex"]
                rows = sorted(zip(sheet.values[begin:end], sheet.formats[begin:end]), key=lambda pair: pair[0][column])
                sheet.values[begin:end] = [row[0] for row in rows]
                sheet.formats[begin:end] = [row[1] for row in rows]
            elif kind == "repeatCell":
                area = data["range"]
                sheet = target(area["sheetId"])
                for row in range(area["startRowIndex"], area["endRowIndex"]):
                    for col in range(area["startColumnIndex"], area["endColumnIndex"]):
                        sheet.values[row][col] = ""
            elif kind in ("insertDimension", "deleteDimension"):
                area = data["range"]
                sheet = target(area["sheetId"])
                start = area["startIndex"]
                if kind == "insertDimension":
                    sheet.values.insert(start, [])
                    sheet.formats.insert(start, [])
                else:
                    del sheet.values[start:area["endIndex"]]
                    del sheet.formats[start:area["endIndex"]]
            elif kind == "copyPaste":
                source, dest = data["source"], data["destination"]
                sheet = target(dest["sheetId"])
                key = "userEnteredFormat" if data["pasteType"] == "PASTE_FORMAT" else "dataValidation"
                for row in range(dest["startRowIndex"], dest["endRowIndex"]):
                    for col in range(dest["startColumnIndex"], dest["endColumnIndex"]):
                        ensure(sheet, row, col)
                        src = source["startRowIndex"]
                        extra = sheet.formats[src][col] if col < len(sheet.formats[src]) else {}
                        if key in extra:
                            sheet.formats[row][col][key] = copy.deepcopy(extra[key])
            elif kind == "setDataValidation":
                area = data["range"]
                sheet = target(area["sheetId"])
                for row in range(area["startRowIndex"], area["endRowIndex"]):
                    for col in range(area["startColumnIndex"], area["endColumnIndex"]):
                        ensure(sheet, row, col)
                        sheet.formats[row][col]["dataValidation"] = copy.deepcopy(data["rule"])
            elif kind == "deleteRange":
                area = data["range"]
                sheet = target(area["sheetId"])
                column = area["startColumnIndex"]
                for row in range(area["startRowIndex"], len(sheet.values) - 1):
                    sheet.values[row][column] = sheet.values[row + 1][column]
                sheet.values[-1][column] = ""
            elif kind == "appendDimension":
                target(data["sheetId"]).col_count += data["length"]
            else:
                raise AssertionError("Unexpected native Sheets operation: " + kind)


def fixture_store():
    books = {}
    books.update({key: Book(books) for key in ("input", "output", "master")})
    state = initial_settings()
    books["input"].sheets[TAB] = Sheet(TAB, [HEADERS, ["initial", "2026-11-02T00:00:00+00:00", "initialized", "{}", json.dumps(state)]])
    headers = ["日付"] + [f"field{i}" for i in range(1, 19)] + ["ID", "GOOD", "BAD"]
    for book, title in (("input", "変換前_s11"), ("output", "出力結果_s11"), ("output", "変換前_s11")):
        books[book].sheets[title] = Sheet(title, [["戦績"], headers], books)
    books["master"].sheets["STRIKER"] = Sheet("STRIKER", [["キャラ名", "射程", "遮蔽", "攻撃属性", "アイコン"],
                                                                 ["ユウカ", "650", "TRUE", "爆発", "https://example.com/a.png"]])
    books["master"].sheets["SPECIAL"] = Sheet("SPECIAL", [["キャラ名", "アイコン"], ["ヒビキ", "https://example.com/b.png"]])
    books["output"].sheets["辞書"] = Sheet("辞書", [["ユウカ"], ["ヒビキ"]])
    books["input"].sheets[NOTICES_TAB] = Sheet(NOTICES_TAB, [NOTICE_HEADERS, ["legacy", "2026-10-07", "以前のお知らせ", "TRUE", 1, "legacy-revision", "2026-10-07T00:00:00+00:00"]])
    client = Mock()
    client.open_by_key.side_effect = lambda key: books[key]
    return AdminStore(lambda: client), books


class AdminFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("BATTLELOG_TEST_TMP"))
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {"BATTLELOG_DATA_DIR": self.temp.name, "BATTLELOG_SKIP_DOTENV": "1",
                                          "BATTLELOG_ADMIN_SHEET_ID": "input", "BATTLELOG_SHEET_ID": "input",
                                          "OUTPUT_SHEET_ID": "output", "CHARDATA_SHEET_ID": "master",
                                          "BATTLELOG_JOURNAL_SHEET_ID": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.network = patch("requests.sessions.Session.request", side_effect=AssertionError("Network disabled"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.store, self.books = fixture_store()

    def revision(self):
        return self.store.read(force=True)["revision"]


class AdminTests(AdminFixture):
    def test_character_edit_preserves_other_columns_and_is_recoverable(self):
        before = self.store.characters()[0]
        fields = dict(before, original=before["name"], image="https://example.com/new.png", range="750", cover="0", base_hash=character_hash(before))
        self.store.save_character(self.revision(), fields)
        row = self.books["master"].worksheet("STRIKER").values[1]
        self.assertEqual(row[:5], ["ユウカ", "750", False, "爆発", "https://example.com/new.png"])
        event = self.store.read(force=True)["events"][-1]
        self.assertTrue(all(event["details"]["before"][key] == value for key,value in before.items()))
        fields = dict(before, original=before["name"], cover="1", base_hash=character_hash(self.store.characters()[0]))
        self.store.save_character(self.revision(), fields)
        self.assertEqual(self.store.characters()[0], before)

    def test_duplicate_and_rename_are_rejected(self):
        fields = dict(kind="SPECIAL", name="ユウカ", image="https://example.com/a.png")
        with self.assertRaises(ValueError):
            self.store.save_character(self.revision(), fields)
        fields.update(original="別名", name="新しい名前")
        with self.assertRaises(ValueError):
            self.store.save_character(self.revision(), fields)

    def test_new_character_is_added_to_master_and_dictionary(self):
        fields = dict(kind="SPECIAL", name="新キャラ", reading="しんきゃら", image="https://example.com/new.png")
        self.store.save_character(self.revision(), fields)
        self.assertIn("新キャラ", self.books["output"].worksheet("辞書").col_values(1))
        self.assertEqual([c["name"] for c in self.store.characters()], ["ユウカ", "新キャラ", "ヒビキ"])
        with self.assertRaises(Conflict):
            self.store.save_character("initial", dict(kind="SPECIAL", name="別キャラ", reading="べつきゃら", image="https://example.com/a.png"))
        self.assertNotIn("別キャラ", self.books["master"].worksheet("SPECIAL").col_values(1))

    def test_invalid_image_url_never_writes_master_or_history(self):
        with self.assertRaises(ValueError):
            self.store.save_character(self.revision(), dict(kind="SPECIAL", name="新キャラ", image="javascript:alert(1)"))
        self.assertEqual(self.revision(), "initial")
        self.assertEqual(len(self.store.characters()), 2)

    def test_stale_character_form_cannot_overwrite_a_manual_sheet_edit(self):
        before = self.store.characters()[0]
        self.books["master"].worksheet("STRIKER").values[1][1] = "750"
        with self.assertRaises(Conflict):
            self.store.save_character(self.revision(), dict(before, original=before["name"], base_hash=character_hash(before)))

    def test_master_failure_leaves_a_pending_recovery_record(self):
        with patch.object(self.books["master"], "batch_update", side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                self.store.save_character(self.revision(), dict(kind="SPECIAL", name="新キャラ", reading="しんきゃら", image="https://example.com/x.png"))
        self.assertEqual(self.store.read(force=True)["events"][-1]["action"], "character_pending")

    def test_prepare_is_idempotent_and_does_not_copy_battlelog_rows(self):
        self.books["input"].worksheet("変換前_s11").values.append(["existing battlelog"])
        self.assertEqual(self.store.prepare_season(self.revision(), "s12"), [])
        self.assertEqual(len(self.books["input"].worksheet("変換前_s12").values), 2)
        self.assertEqual(self.store.prepare_season(self.revision(), "s12"), [])
        self.assertEqual(self.books["input"].worksheet("変換前_s11").values[-1], ["existing battlelog"])
        formula = self.books["output"].worksheet("変換前_s12").values[0][0]
        self.assertEqual(formula, '=IMPORTRANGE("input","変換前_s12!A1:Z1000")')

    def test_existing_wrong_sheet_is_not_overwritten(self):
        self.books["input"].sheets["変換前_s12"] = Sheet("変換前_s12", [["do not change"]])
        with self.assertRaises(ValueError):
            self.store.prepare_season(self.revision(), "s12")
        self.assertEqual(self.books["input"].worksheet("変換前_s12").values, [["do not change"]])

    def test_distinct_input_and_output_labels_keep_the_same_id_positions(self):
        self.books["output"].worksheet("出力結果_s11").values[1][1] = "出力用の別の見出し"
        self.assertEqual(self.store.prepare_season(self.revision(), "s12"), [])
        headers = self.books["output"].worksheet("出力結果_s12").values[1]
        headers[19], headers[20] = headers[20], headers[19]
        self.assertTrue(self.store.check_season("s12"))

    def test_reservation_switches_exactly_at_japan_time_without_a_background_job(self):
        self.store.prepare_season(self.revision(), "s12")
        self.store.set_schedule(self.revision(), "s12", "2030-01-01T15:00", now=datetime(2029, 1, 1, tzinfo=timezone.utc))
        state = self.store.read(force=True)["state"]
        cutoff = datetime(2030, 1, 1, 6, 0, tzinfo=timezone.utc)
        self.assertEqual(effective_settings(state, cutoff - timedelta(microseconds=1))[0], "s11")
        self.assertEqual(effective_settings(state, cutoff)[0], "s12")
        self.assertNotIn("s12", [s["key"] for s in effective_settings(state, cutoff - timedelta(seconds=1))[1]])
        self.assertIn("s11", [s["key"] for s in effective_settings(state, cutoff)[1]])
        restarted, _ = fixture_store()
        restarted._books["input"] = self.books["input"]
        self.assertEqual(effective_settings(restarted.read(force=True)["state"], cutoff)[0], "s12")

    def test_invalid_unready_or_stale_reservations_do_not_save(self):
        for key in ("../s12", "s0", "s12345", "S12"):
            with self.assertRaises(ValueError):
                self.store.prepare_season(self.revision(), key)
        self.store.prepare_season(self.revision(), "s12")
        with self.assertRaises(ValueError):
            self.store.set_schedule(self.revision(), "s12", "2000-01-01T00:00")
        self.books["output"].worksheet("出力結果_s12").values = [["bad headers"]]
        with self.assertRaises(ValueError):
            self.store.set_schedule(self.revision(), "s12", "2030-01-01T15:00")
        self.assertIsNone(self.store.read(force=True)["state"]["schedule"])

    def test_cancel_reservation_preserves_current_season(self):
        self.store.prepare_season(self.revision(), "s12")
        self.store.set_schedule(self.revision(), "s12", "2030-01-01T15:00")
        self.store.cancel_schedule(self.revision())
        state = self.store.read(force=True)["state"]
        self.assertIsNone(state["schedule"])
        self.assertEqual(state["current"], "s11")

    def test_google_outage_uses_known_schedule_and_a_fresh_host_fails_closed(self):
        self.store.read(force=True)
        with patch.object(self.store, "read", side_effect=ConnectionError()):
            self.assertEqual(self.store.public()["current"], "s11")
        Path(self.temp.name, ".battlelog_runtime/admin-settings.json").unlink()
        Path(self.temp.name, ".battlelog_runtime/admin-settings.json.bak").unlink(missing_ok=True)
        restarted, _ = fixture_store()
        with patch.object(restarted, "read", side_effect=ConnectionError()):
            with self.assertRaises(RuntimeError):
                restarted.public()

    def test_kana_order_includes_voicing_and_kanji_readings(self):
        from battlelog_characters import gojuon_key
        names = ["ミカ", "御坂美琴", "カスミ", "カズサ", "シロコ", "食蜂操祈", "初音ミク", "佐天涙子"]
        self.assertEqual(sorted(names, key=gojuon_key), ["カズサ", "カスミ", "佐天涙子", "食蜂操祈", "シロコ", "初音ミク", "ミカ", "御坂美琴"])

    def test_new_character_is_sorted_with_boolean_checkbox_and_fullwidth_parentheses(self):
        fields = dict(kind="STRIKER", name="アコ(レーシング)(通常)", image="https://example.com/image(x).png", range="650", cover="0")
        self.store.save_character(self.revision(), fields)
        sheet = self.books["master"].worksheet("STRIKER")
        self.assertEqual(sheet.values[1][0], "アコ（レーシング）（通常）")
        self.assertIs(sheet.values[1][2], False)
        self.assertEqual(sheet.values[1][4], "https://example.com/image(x).png")
        self.assertEqual(sheet.formats[1][2]["dataValidation"]["condition"]["type"], "BOOLEAN")
        self.assertEqual([c["name"] for c in self.store.characters()], ["アコ（レーシング）（通常）", "ユウカ", "ヒビキ"])
        self.assertEqual(self.books["output"].worksheet("辞書").col_values(1)[:3], ["アコ（レーシング）（通常）", "ユウカ", "ヒビキ"])

    def test_delete_and_restore_preserve_attributes_formulas_notes_and_formats(self):
        sheet = self.books["master"].worksheet("STRIKER")
        sheet.values[1][3] = "=1+1"
        sheet.formats[1][3] = {"note":"keep this note", "userEnteredFormat":{"backgroundColor":{"red":1}}}
        before = self.store.characters()[0]
        battlelogs = copy.deepcopy(self.books["input"].worksheet("変換前_s11").values)
        self.store.delete_character(self.revision(), "STRIKER", "ユウカ", character_hash(before))
        self.assertNotIn("ユウカ", [c["name"] for c in self.store.characters()])
        self.assertNotIn("ユウカ", self.books["output"].worksheet("辞書").col_values(1))
        event = self.store.read(force=True)["events"][-1]
        self.store.restore_deleted_character(self.revision(), event["revision"])
        restored = next(c for c in self.store.characters() if c["name"] == "ユウカ")
        self.assertEqual(sheet.values[restored["row"]-1][3], "=1+1")
        self.assertEqual(sheet.formats[restored["row"]-1][3]["note"], "keep this note")
        self.assertEqual(sheet.formats[restored["row"]-1][3]["userEnteredFormat"], {"backgroundColor":{"red":1}})
        self.assertEqual(battlelogs, self.books["input"].worksheet("変換前_s11").values)
        with self.assertRaises(Conflict):
            self.store.restore_deleted_character(self.revision(), event["revision"])

    def test_partial_delete_can_be_restored_from_its_start_record(self):
        before = self.store.characters()[0]
        with patch.object(self.books["output"], "batch_update", side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                self.store.delete_character(self.revision(), "STRIKER", "ユウカ", character_hash(before))
        event = self.store.read(force=True)["events"][-1]
        self.assertEqual(event["action"], "character_delete_pending")
        self.store.restore_deleted_character(self.revision(), event["revision"])
        self.assertIn("ユウカ", [c["name"] for c in self.store.characters()])

    def test_stale_deletion_does_not_change_rows(self):
        with self.assertRaises(Conflict):
            self.store.delete_character(self.revision(), "STRIKER", "ユウカ", "old-hash")
        self.assertEqual(len(self.store.characters()), 2)

    def test_dictionary_keeps_extra_legacy_candidates_and_other_columns(self):
        dictionary = self.books["output"].worksheet("辞書")
        dictionary.values = [["ヒビキ", "keep"], ["旧表記"], ["ユウカ"]]
        self.store.sync_dictionary()
        self.assertEqual(dictionary.col_values(1), ["ユウカ", "ヒビキ", "旧表記"])
        self.assertEqual(dictionary.values[0][1], "keep")

    def test_notice_drafts_publish_edit_restore_and_fullwidth_parentheses(self):
        fields = {"date":"2026-11-03", "text":"新しい(お知らせ)(確認)", "published":"0"}
        added = self.store.save_notice(self.revision(), fields)
        self.assertEqual(added["text"], "新しい（お知らせ）（確認）")
        self.assertNotIn(added["id"], [n["id"] for n in self.store.public_notices()])
        fields.update(id=added["id"], base_revision=added["revision"], published="1")
        published = self.store.save_notice(self.revision(), fields)
        self.assertEqual(self.store.public_notices()[0]["id"], published["id"])
        event = self.store.read(force=True)["events"][-1]
        self.store.restore_notice(self.revision(), event["revision"])
        self.assertNotIn(added["id"], [n["id"] for n in self.store.public_notices()])

    def test_hidden_notices_do_not_fall_back_to_old_published_html(self):
        with patch("battlelog_notices.time.monotonic", return_value=10):
            item = self.store.notices(force=True)[0]
            self.store.save_notice(self.revision(), {**item, "base_revision":item["revision"], "published":"0"})
            self.assertEqual(self.store.public_notices(), [])

    def test_legacy_notice_import_retains_existing_paragraphs(self):
        from battlelog_notices import legacy_notices
        items = legacy_notices()
        self.assertEqual(len(items), 44)
        self.assertEqual(items[0]["date"], "2026-10-07")
        self.assertIn("ツムギ", items[0]["text"])
        self.assertTrue(all("<" not in item["text"] for item in items))


class SeasonNoticeTests(AdminFixture):
    cutoff = datetime(2029, 12, 31, 15, 30, tzinfo=timezone.utc)

    def schedule(self, local_time="2030-01-01T00:30"):
        self.store.prepare_season(self.revision(), "s12")
        self.store.set_schedule(self.revision(), "s12", local_time,
                                now=datetime(2029, 1, 1, tzinfo=timezone.utc))

    def restart(self):
        return AdminStore(self.store.client_factory)

    def automatic_rows(self):
        return [row for row in self.books["input"].worksheet(NOTICES_TAB).get_all_values()[1:] if row[0] != "legacy"]

    def test_publish_once_at_cutoff_with_japan_date_and_after_restart(self):
        self.schedule()
        self.assertFalse(self.store.publish_due_season_notice(self.cutoff - timedelta(microseconds=1)))
        self.assertEqual(self.automatic_rows(), [])
        self.assertTrue(self.store.publish_due_season_notice(self.cutoff))
        row = self.automatic_rows()[0]
        self.assertEqual(row[1:4], ["2030-01-01", "シーズン12に更新しました。", "TRUE"])
        self.assertFalse(self.store.publish_due_season_notice(self.cutoff + timedelta(days=1)))
        self.assertFalse(self.restart().publish_due_season_notice(self.cutoff + timedelta(days=1)))
        self.assertEqual(len(self.automatic_rows()), 1)

    def test_cancel_and_reschedule_do_not_publish_the_old_reservation(self):
        self.schedule()
        original = self.store.read(force=True)["state"]["season_notice"]["id"]
        self.store.set_schedule(self.revision(), "s12", "2030-01-02T00:30",
                                now=datetime(2029, 1, 1, tzinfo=timezone.utc))
        self.assertNotEqual(self.store.read(force=True)["state"]["season_notice"]["id"], original)
        self.assertFalse(self.store.publish_due_season_notice(self.cutoff))
        self.store.cancel_schedule(self.revision())
        self.assertFalse(self.restart().publish_due_season_notice(self.cutoff + timedelta(days=2)))
        self.assertEqual(self.automatic_rows(), [])

    def test_concurrent_requests_do_not_publish_duplicates(self):
        self.schedule()
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(lambda _: self.restart().publish_due_season_notice(self.cutoff), range(4)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(len(self.automatic_rows()), 1)

    def test_lost_sheet_response_reconciles_without_writing_a_second_row(self):
        self.schedule()
        sheet = self.books["input"].worksheet(NOTICES_TAB)
        original = sheet.update

        def lost_response(*args, **kwargs):
            original(*args, **kwargs)
            raise TimeoutError("response lost after write")

        with patch.object(sheet, "update", side_effect=lost_response):
            with self.assertRaises(TimeoutError):
                self.store.publish_due_season_notice(self.cutoff)
        with patch.object(sheet, "update", side_effect=AssertionError("must not write again")):
            self.assertTrue(self.restart().publish_due_season_notice(self.cutoff))
        self.assertEqual(len(self.automatic_rows()), 1)

    def test_reserved_row_is_completed_before_a_manual_notice_is_added(self):
        self.schedule()
        sheet = self.books["input"].worksheet(NOTICES_TAB)
        with patch.object(sheet, "update", side_effect=TimeoutError("before write")):
            with self.assertRaises(TimeoutError):
                self.store.publish_due_season_notice(self.cutoff)
        restarted = self.restart()
        # Reading the list recovers the reserved row even after a clock adjustment.
        restarted.notices(force=True)
        revision = restarted.read(force=True)["revision"]
        restarted.save_notice(revision, {"date": "2030-01-01", "text": "手動のお知らせ", "published": "1"})
        self.assertEqual([row[2] for row in self.automatic_rows()], ["シーズン12に更新しました。", "手動のお知らせ"])

    def test_reserved_row_never_overwrites_an_external_notice(self):
        self.schedule()
        sheet = self.books["input"].worksheet(NOTICES_TAB)
        with patch.object(sheet, "update", side_effect=TimeoutError("before write")):
            with self.assertRaises(TimeoutError):
                self.store.publish_due_season_notice(self.cutoff)
        other = ["external", "2030-01-01", "別のお知らせ", True, 2, "external-revision", "2030-01-01T00:00:00+00:00"]
        sheet.append_row(other)
        with self.assertRaises(Conflict):
            self.restart().publish_due_season_notice(self.cutoff)
        self.assertEqual(sheet.values[-1], other)

    def test_lost_completion_response_is_safe_after_restart(self):
        self.schedule()
        original = self.store.commit

        def lost_response(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[1] == "season_notice_published":
                raise TimeoutError("completion response lost")
            return result

        with patch.object(self.store, "commit", side_effect=lost_response):
            with self.assertRaises(TimeoutError):
                self.store.publish_due_season_notice(self.cutoff)
        self.assertFalse(self.restart().publish_due_season_notice(self.cutoff))
        self.assertEqual(len(self.automatic_rows()), 1)

    def test_edited_or_hidden_announcement_is_not_republished(self):
        self.schedule()
        self.store.publish_due_season_notice(self.cutoff)
        item = next(row for row in self.store.notices() if row["id"] != "legacy")
        self.store.save_notice(self.revision(), {**item, "base_revision": item["revision"],
                                               "text": "修正したお知らせ", "published": "0"})
        self.assertFalse(self.restart().publish_due_season_notice(self.cutoff + timedelta(days=1)))
        self.assertEqual(self.automatic_rows()[0][2:4], ["修正したお知らせ", "FALSE"])

    def test_manual_change_announces_once_and_noop_does_not(self):
        self.store.set_current(self.revision(), "s11")
        self.assertFalse(self.store.publish_due_season_notice())
        with patch.object(self.store, "check_season", return_value=[]):
            self.store.set_current(self.revision(), "s10")
        self.assertTrue(self.store.publish_due_season_notice())
        self.assertFalse(self.restart().publish_due_season_notice())
        self.assertEqual(self.automatic_rows()[0][2], "シーズン10に更新しました。")

    def test_old_settings_are_not_announced_retroactively(self):
        self.store.prepare_season(self.revision(), "s12")
        state = self.store.read(force=True)["state"]
        state["schedule"] = {"season": "s12", "at": "2000-01-01T00:00:00+00:00"}
        self.store.commit(self.revision(), "schedule_saved", {}, state)
        self.assertFalse(self.store.publish_due_season_notice())
        self.assertEqual(self.automatic_rows(), [])

    def test_existing_future_reservation_is_adopted_before_cutoff(self):
        self.store.prepare_season(self.revision(), "s12")
        state = self.store.read(force=True)["state"]
        state["schedule"] = {"season": "s12", "at": self.cutoff.isoformat()}
        self.store.commit(self.revision(), "schedule_saved", {}, state)
        self.assertFalse(self.store.publish_due_season_notice(self.cutoff - timedelta(days=1)))
        self.assertEqual(self.automatic_rows(), [])
        self.assertTrue(self.restart().publish_due_season_notice(self.cutoff))
        self.assertEqual(self.automatic_rows()[0][2], "シーズン12に更新しました。")

    def test_announcement_failure_does_not_prevent_the_season_switch(self):
        self.store.prepare_season(self.revision(), "s12")
        now = datetime.now(timezone.utc)
        at = now - timedelta(hours=1)
        local_time = at.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%dT%H:%M")
        self.store.set_schedule(self.revision(), "s12", local_time, now=now - timedelta(days=1))
        sheet = self.books["input"].worksheet(NOTICES_TAB)
        with patch.object(sheet, "update", side_effect=TimeoutError("before write")), \
             self.assertLogs("battlelog_admin_store", level="ERROR"):
            state = self.store.public()
        self.assertEqual(effective_settings(state)[0], "s12")
        self.assertTrue(self.restart().publish_due_season_notice())
        self.assertEqual(len(self.automatic_rows()), 1)

    def test_new_reservation_preserves_the_previous_due_announcement(self):
        self.schedule()
        self.store.prepare_season(self.revision(), "s13")
        self.store.set_schedule(self.revision(), "s13", "2031-01-02T00:30",
                                now=datetime(2031, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(self.automatic_rows()[0][2], "シーズン12に更新しました。")
        self.assertEqual(self.store.read(force=True)["state"]["season_notice"]["season"], "s13")


class AdminWebTests(AdminFixture):
    def setUp(self):
        super().setUp()
        from Blue_Archive_Battlelog_collect_public.app import app
        self.app = app
        self.config = patch.dict(app.config, SECRET_KEY="offline-test-key", TESTING=True)
        self.config.start()
        self.addCleanup(self.config.stop)
        self.login_env = patch.dict(os.environ, BATTLELOG_ADMIN_PASSWORD_HASH=generate_password_hash("offline-test-password", method="pbkdf2:sha256:1000"))
        self.login_env.start()
        self.addCleanup(self.login_env.stop)
        for module in ("battlelog_admin", "battlelog_admin_store"):
            patched = patch(module + ".store", self.store)
            patched.start()
            self.addCleanup(patched.stop)
        patched = patch("Blue_Archive_Battlelog_collect_public.app.management_store", self.store)
        patched.start()
        self.addCleanup(patched.stop)
        self.client = app.test_client()

    def get(self, path):
        return self.client.get(path, base_url="https://localhost")

    def post(self, path, data):
        return self.client.post(path, data=data, base_url="https://localhost")

    def login(self):
        response = self.get("/admin/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', response.get_data(as_text=True))[1]
        self.assertEqual(self.post("/admin/login", {"csrf": csrf, "password": "offline-test-password"}).status_code, 302)
        home = self.get("/admin/")
        self.csrf = re.search(r'name="csrf" value="([^"]+)"', home.get_data(as_text=True))[1]

    def test_amaneku_lifecycle_and_data_boundaries(self):
        import spreadsheet_manager as general
        from battlelog_amaneku import circle, combined, private_prefix
        from battlelog_circle_login import create_circle_app
        from werkzeug.middleware.dispatcher import DispatcherMiddleware
        from werkzeug.test import Client
        from werkzeug.wrappers import Response

        self.login()
        state = self.store.read()["state"]
        state["current"] = "s12"
        state["seasons"].append({"key": "s12", "label": "s12"})
        self.store.commit(self.revision(), "test", {}, state)
        with patch.dict(os.environ, BATTLELOG_ADMIN_SESSION_KEY="test-session"), \
             patch("battlelog_amaneku.store", self.store), patch("battlelog_circle_login.store", self.store):
            prefix = private_prefix()
            app = create_circle_app(prefix)
            client = Client(DispatcherMiddleware(self.app, {prefix: app}), Response)
            base = "https://localhost" + prefix
            self.assertEqual(client.get(base + "/").status_code, 404)
            self.assertIn(prefix, self.get("/admin/amaneku").get_data(as_text=True))
            password = "amaneku-test-password"
            def activate(value):
                return self.post("/admin/amaneku", {"action":"password", "revision":self.revision(),
                                 "csrf":self.csrf, "password":value, "repeat":value})
            self.assertEqual(activate(password).status_code, 302)
            self.assertEqual(client.get(base+"/upload").status_code, 302)
            for path in ("/static/icons/tate.png", "/uploads/test.png"):
                response = client.get(base + path)
                self.assertEqual(response.status_code, 401)
                self.assertIn("noindex", response.headers["X-Robots-Tag"])
            self.assertEqual(client.post(base+"/api/search", json={}).status_code, 401)
            response = client.get(base + "/", follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            token = re.search(r'name="circle_csrf" value="([^"]+)"', response.get_data(as_text=True))[1]
            self.assertEqual(client.post(base+"/login", data={"password":password}).status_code, 400)
            login = client.post(base+"/login", data={"password":password, "circle_csrf":token})
            self.assertEqual(login.status_code, 302)
            self.assertEqual(login.location, prefix + "/")
            self.assertEqual(app.permanent_session_lifetime, timedelta(days=14))
            with client.get(base+"/static/icons/tate.png") as icon:
                self.assertEqual(icon.status_code, 200)
            upload = client.get(base+"/upload")
            self.assertIn(prefix+"/upload", upload.get_data(as_text=True))
            self.assertEqual(client.post(base+"/api/search", json={"side":"attack","season":"s9"}).status_code, 400)
            self.assertEqual(client.post(base+"/api/add_battlelog",json={}).status_code, 404)
            original = ["2026-12-02 13:14:15", "name", "Lose", "ユウカ", "", "", "", "ヒビキ",
                        "", "", "name2", "Win", "ユウカ", "", "", "", "", ""]
            from battlelog_submission import issue_token
            csrf = re.search(r'name="circle_csrf" value="([^"]+)"', upload.get_data(as_text=True))[1]
            from test_maintenance import PNG
            processor = Mock(return_value=original)
            with patch("Blue_Archive_Battlelog_collect_public.main.process_image", processor):
                confirmation = client.post(base+"/upload", data={"image_file": (io.BytesIO(PNG), "x.png"),
                          "circle_csrf": csrf, "season": "s12"})
            self.assertEqual(confirmation.status_code, 200)
            processor.assert_called_once_with(PNG, season="s12")
            self.assertIn("data:image/png;base64,", confirmation.get_data(as_text=True))
            self.assertIn("no-store", confirmation.headers["Cache-Control"])
            self.assertEqual(client.get(base+"/uploads/x.png").status_code, 404)
            self.assertFalse((Path(self.temp.name)/"uploads").exists())
            self.assertFalse((Path(self.temp.name)/".battlelog_runtime/amaneku-images").exists())
            form = dict(circle_csrf=csrf, confirmation_token=issue_token("limited", "s12"), season="s12")
            form.update({f"field{i}": value for i, value in enumerate(original)})
            for _ in range(2):
                self.assertEqual(client.post(base + "/upload/confirm", data=form).status_code, 302)
            self.assertEqual(len(circle.get()), 1)
            private = circle.refresh()[0]
            self.assertEqual(private["プレイヤー名"], "")
            self.assertEqual(private["ASP1"], "ヒビキ")
            self.assertEqual(private["ID"], "1")
            self.assertNotIn("あまねく_出力結果_s12", self.books["output"].sheets)
            general._store.save("s12", [dict(private, D1="一般の戦績", source="限定")])
            import defense_suggester as public_defense
            import defense_suggester_limited as private_defense
            for loader, count, scope in ((public_defense, 1, "general"), (private_defense, 2, "limited")):
                with patch.object(loader, "get_striker_list_from_sheet", return_value=[]), \
                     patch.object(loader, "get_special_list_from_sheet", return_value=[]), \
                     patch.object(loader, "suggest") as model:
                    loader.suggest_defense_teams(season="s12")
                    self.assertEqual(len(model.call_args.args[0]), count)
                    self.assertEqual(model.call_args.kwargs["scope"], scope)
            import spreadsheet_manager_limited as limited
            with patch.object(limited, "get_other_icon", return_value=""):
                self.assertCountEqual([t["source"] for t in limited.get_latest_loser_teams()], ["一般", "限定"])
            self.assertEqual(len(combined()), 2)
            self.assertEqual(len(combined(only_limited=True)), 1)
            self.assertEqual([row["D1"] for row in general.get_output_sheet_cache("s12")], ["一般の戦績"])
            for only, expected in ((False, 2), (True, 1)):
                response = client.post(base+"/api/search", json={"side":"attack","season":"s12",
                                       "characters":["ユウカ","","","","",""], "only_limited":only, "page":1})
                self.assertEqual(response.json["total"], expected)
                self.assertEqual(len(response.json["results"]), expected)
                self.assertEqual({r["source"] for r in response.json["results"]},
                                 {"限定"} if only else {"限定", "一般"})
            query = {"side":"attack", "season":"s12"}
            self.assertEqual(client.post(base+"/api/search", json=query).status_code, 400)
            query["only_limited"] = True
            listing = client.post(base+"/api/search", json=query).get_json()
            self.assertEqual(listing["total"], 1)
            self.assertEqual(listing["results"][0]["source"], "限定")
            other = dict(private, 勝敗="Win", 勝敗_2="Lose", D1="別の生徒")
            with patch.object(circle, "get", return_value=[private]+[dict(other, ID=str(i)) for i in range(2, 33)]):
                def count(**params):
                    return client.post(base+"/api/search", json={**query, **params}).get_json()["total"]
                self.assertEqual(count(side="attack"), 1)
                self.assertEqual(count(side="defense"), 31)
                self.assertEqual(count(side="attack", characters=["ユウカ"]+[""]*5), 1)
                self.assertEqual(count(side="defense", characters=["別の生徒"]+[""]*5), 31)
                self.assertEqual(count(side="defense", characters=["ユウカ"]+[""]*5), 0)
                self.assertEqual(client.post(base+"/api/search", json=dict(query, side="both", only_limited=False)).status_code, 400)
                query.pop("side")
                first = client.post(base+"/api/search", json=query).get_json()
                self.assertEqual(first["total"], 31)
                self.assertEqual(len(first["results"]), 30)
                self.assertEqual({r["winner_type"] for r in first["results"]}, {"attack"})
                last = client.post(base+"/api/search", json=dict(query,page=2)).get_json()
                self.assertEqual(len(last["results"]), 1)
            for path in ("/", "/search"):
                html = client.get(base+path).get_data(as_text=True)
                self.assertEqual(html.count('<span class="amaneku-badge">限定</span>2026-12-02'), 1)
            with patch("Blue_Archive_Battlelog_collect.app_limited.get_striker_list_from_sheet", return_value=[]), \
                 patch("Blue_Archive_Battlelog_collect.app_limited.get_special_list_from_sheet", return_value=[]), \
                 patch("Blue_Archive_Battlelog_collect.app_limited.get_latest_loser_teams", return_value=[]):
                for path in ("/", "/search", "/defense_suggest", "/guide", "/contact.html", "/privacy.html", "/tips"):
                    page = client.get(base + path)
                    self.assertEqual(page.status_code, 200, path)
                    self.assertIn("noindex", page.headers["X-Robots-Tag"])
                    self.assertEqual(page.headers["Referrer-Policy"], "no-referrer")
                    self.assertIn("no-store", page.headers["Cache-Control"])
                    html = page.get_data(as_text=True)
                    self.assertEqual(html.count("<title>"), 1)
                    self.assertIn("｜あまねく限定版・対抗戦DB</title>", html)
                    self.assertIn('rel="icon"', html)
            self.assertEqual(self.get("/admin/amaneku").status_code, 200)
            self.assertIn("あまねく限定版", self.get("/admin/characters/repair?scope=limited").get_data(as_text=True))
            self.assertEqual(activate("another-test-password").status_code, 302)
            self.assertEqual(client.get(base+"/upload").status_code, 302)
            self.assertEqual(self.post("/admin/amaneku", {"action":"disable", "revision":self.revision(),
                                                          "csrf":self.csrf}).status_code, 302)
            self.assertEqual(client.get(base+"/login").status_code, 404)

    def test_notice_audience_is_preserved_on_reload(self):
        for audience in ("limited", "both", "general"):
            self.store.save_notice(self.revision(), {"date":"2026-12-04", "text":audience,
                                                    "audience":audience, "published":"1"})
        fresh = AdminStore(self.store.client_factory)
        self.assertEqual({n["text"] for n in fresh.public_notices("limited")}, {"limited","both"})
        self.assertEqual({n["text"] for n in fresh.public_notices()}, {"general","both","以前のお知らせ"})

    def test_unauthenticated_access_csrf_and_password_rotation(self):
        self.assertEqual(self.get("/admin/characters").status_code, 302)
        self.assertEqual(self.post("/admin/seasons/prepare", {"season": "s12"}).status_code, 400)
        self.login()
        self.assertEqual(self.get("/admin/characters").status_code, 200)
        with patch.dict(os.environ, BATTLELOG_ADMIN_PASSWORD_HASH="rotated"):
            self.assertEqual(self.get("/admin/characters").status_code, 302)

    def test_login_remains_valid_for_14_days(self):
        issued_at = 1800000000
        with patch("itsdangerous.timed.TimestampSigner.get_timestamp", return_value=issued_at):
            self.login()
        cookie = self.client.get_cookie("battlelog_admin", path="/admin")
        self.assertIsNotNone(cookie.expires)
        for age, expected in ((13 * 24 * 60 * 60, 200), (14 * 24 * 60 * 60 + 1, 302)):
            with self.subTest(age_seconds=age):
                client = self.app.test_client()
                client.set_cookie("battlelog_admin", cookie.value, path="/admin", secure=True)
                with patch("itsdangerous.timed.TimestampSigner.get_timestamp", return_value=issued_at + age):
                    response = client.get("/admin/", base_url="https://localhost")
                self.assertEqual(response.status_code, expected)
                if expected == 302:
                    self.assertTrue(response.location.endswith("/admin/login"))

    def test_submission_timestamp_strings_are_displayed_in_japan_time(self):
        from battlelog_admin import admin_time
        self.assertEqual(admin_time("0"), "1970/01/01 09:00")
        self.assertEqual(admin_time("2030-01-01T06:00:00+00:00"), "2030/01/01 15:00")

    def test_admin_pages_render_and_are_not_cached_or_framed(self):
        self.login()
        for path in ("/admin/", "/admin/characters", "/admin/characters?kind=STRIKER&name=ユウカ", "/admin/seasons", "/admin/notices", "/admin/history", "/admin/status"):
            response = self.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["X-Frame-Options"], "DENY")

    def test_authenticated_forms_prepare_schedule_cancel_and_public_upload(self):
        self.login()
        form = {"csrf": self.csrf, "revision": self.revision(), "season": "s12"}
        self.assertEqual(self.post("/admin/seasons/prepare", form).status_code, 302)
        form.update(revision=self.revision(), at="2030-01-01T15:00")
        self.assertEqual(self.post("/admin/seasons/schedule", form).status_code, 302)
        response = self.get("/upload")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('value="s12"', response.get_data(as_text=True))
        form.update(revision=self.revision())
        self.assertEqual(self.post("/admin/seasons/cancel", form).status_code, 302)

    def test_public_upload_uses_effective_reserved_season(self):
        self.store.prepare_season(self.revision(), "s12")
        state = self.store.read(force=True)["state"]
        state["schedule"] = {"season": "s12", "at": "2000-01-01T00:00:00+00:00"}
        with patch.object(self.store, "public", return_value=state):
            response = self.get("/upload")
        self.assertIn('value="s12"', response.get_data(as_text=True))

    def test_old_confirmation_keeps_its_season_after_a_reservation_has_applied(self):
        from battlelog_submission import issue_token
        from Blue_Archive_Battlelog_collect_public import app as module
        token = issue_token("general", "s11")
        state = self.store.read(force=True)["state"]
        state["prepared"] = ["s12"]
        state["schedule"] = {"season": "s12", "at": "2000-01-01T00:00:00+00:00"}
        data = {"season":"s11", "confirmation_token":token, **{f"field{i}":"" for i in range(18)}}
        with patch.object(self.store, "public", return_value=state), patch.object(module, "update_spreadsheet", return_value="12") as insert, patch.object(module, "fetch_latest_output_row_as_dict", return_value={"ID":"12"}), patch.object(module, "append_battlelog_row_from_api"), patch("battlelog_web.wait_for_input"), patch("battlelog_web.run_conversion"):
            response = self.post("/upload/confirm", data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(insert.call_args.kwargs["season"], "s11")

    def setup_delete_rows(self, limited=False, season="s11"):
        from battlelog_amaneku import headers
        from battlelog_storage import SheetStore
        raw_header, output_header = headers(False), headers(True)
        def battle(number, date, character):
            return [date, "", "Win", character, "", "", "", "", "", "", "", "Lose",
                    "ユウカ", "", "", "", "", "", "", str(number), "7", "2"]
        first = battle(153, "2026-12-03 02:06:19", "ヒナ")
        second = battle(154, "2026-12-03 03:06:19", "アル")
        raw = Sheet("raw", [["戦績"], raw_header, first, second], self.books)
        output = Sheet("output", [["戦績"], output_header, first, second], self.books)
        if limited:
            from battlelog_amaneku import CircleStore
            self.books["input"].sheets["あまねく_変換前_"+season] = raw
            self.books["input"].sheets["あまねく_出力結果_"+season] = output
            target = CircleStore()
            target.settings_provider = lambda: (season, [{"key": season}])
        else:
            self.books["input"].sheets["変換前_"+season] = raw
            self.books["output"].sheets["出力結果_"+season] = output
            target = SheetStore("delete-test", season, [{"key": season}], "BATTLELOG_SHEET_ID", "OUTPUT_SHEET_ID",
                                client_factory=self.store.client_factory)
        return target, raw, output, first, second

    def test_battle_management_auth_preview_delete_and_no_id_reuse(self):
        import spreadsheet_manager as manager
        from battlelog_storage import records_from_values
        target, raw, output, first, second = self.setup_delete_rows()
        self.assertEqual(self.get("/admin/battles").status_code, 302)
        self.login()
        with patch.object(manager, "_store", target):
            page = self.get("/admin/battles?season=s11")
            self.assertEqual(page.status_code, 200)
            self.assertIn("ヒナ", page.get_data(as_text=True))
            self.assertEqual(self.post("/admin/battles", {"season":"s11", "row_id":"154"}).status_code, 400)
            form = {"csrf": self.csrf, "season":"s11", "row_id":"154"}
            before = copy.deepcopy(raw.values), copy.deepcopy(output.values)
            preview = self.post("/admin/battles", form)
            self.assertEqual(preview.status_code, 200)
            self.assertEqual((raw.values, output.values), before)
            form["fingerprint"] = re.search(r'name="fingerprint" value="([^"]+)"', preview.get_data(as_text=True))[1]
            target.refresh("s11")
            target.save("s11", target.load("s11")+[dict(records_from_values([[""], output.values[1], second])[0], source="限定", _cache_only=True)])
            result = self.post("/admin/battles", form)
            self.assertEqual(result.status_code, 302)
            self.assertEqual(raw.values[2], first)
            self.assertEqual(output.values[2], first)
            self.assertEqual([v for v in raw.values[3] if v], ["154"])
            self.assertEqual([v for v in output.values[3] if v], ["154"])
            self.assertEqual([row["ID"] for row in target.refresh("s11")], ["153"])
            from battlelog_safety import read_json
            self.assertEqual([row["ID"] for row in read_json(str(target.path("s11"))+".bak")], ["153"])
            # The highest ID must not be recycled after deletion.
            with patch.object(raw, "insert_row", create=True) as insert:
                self.assertEqual(target.insert(first[:18], "s11"), "155")
                self.assertEqual(insert.call_args.args[0][19], "155")

    def test_battle_removal_rejects_changed_or_ambiguous_rows_and_recovers_partial(self):
        from battlelog_delete import remove
        target, raw, output, first, second = self.setup_delete_rows()
        initial = remove(target, "s11", "153")
        output.values[2][3] = "変更後"
        with self.assertRaises(ValueError):
            remove(target, "s11", "153", initial.fingerprint)
        self.assertEqual(raw.values[2], first)
        output.values[2] = first.copy()
        output.values.append(first.copy())
        with self.assertRaises(ValueError):
            remove(target, "s11", "153")
        output.values.pop()
        preview = remove(target, "s11", "153")
        with patch.object(output, "update", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                remove(target, "s11", "153", preview.fingerprint)
        self.assertEqual([x for x in raw.values[2] if x], ["153"])
        self.assertEqual(output.values[2], first)
        retry = remove(target, "s11", "153")
        self.assertEqual(retry.remaining, 1)
        remove(target, "s11", "153", retry.fingerprint)
        self.assertEqual([x for x in output.values[2] if x], ["153"])
        self.assertEqual([row["ID"] for row in target.get("s11")], ["154"])
        self.assertEqual(raw.values[3], second)

    def test_battle_removal_limited_does_not_touch_general(self):
        from battlelog_delete import remove
        target, raw, output, first, second = self.setup_delete_rows(limited=True, season="s12")
        general = self.books["output"].sheets["出力結果_s11"]
        before = copy.deepcopy(general.values)
        with patch("battlelog_amaneku.store", self.store):
            preview = remove(target, "s12", "153")
            remove(target, "s12", "153", preview.fingerprint)
            self.assertEqual([row["ID"] for row in target.get("s12")], ["154"])
        self.assertEqual(general.values, before)
        self.assertEqual(output.values[3], second)

    def test_battle_removal_refuses_pending_submission(self):
        from battlelog_delete import remove
        from battlelog_submission import issue_token, mark
        target, raw, output, first, second = self.setup_delete_rows()
        token = issue_token("general", "s11")
        mark(token, "inserted", "153")
        with self.assertRaises(ValueError):
            remove(target, "s11", "153")
        self.assertEqual(raw.values[2], first)
        mark(token, "complete", "153")
        self.assertEqual(remove(target, "s11", "153").remaining, 2)

    def test_battle_removal_rejects_mirrored_transfer_and_formula(self):
        from battlelog_delete import remove
        target, raw, output, first, second = self.setup_delete_rows()
        self.books["output"].sheets["一般版から転送"] = Sheet("転送", [["戦績"], output.values[1], first], self.books)
        with self.assertRaises(ValueError):
            remove(target, "s11", "153")
        del self.books["output"].sheets["一般版から転送"]
        old = output.get_all_values
        def formula(**kwargs):
            result = old(**kwargs)
            if kwargs.get("value_render_option") == "FORMULA":
                result[2][3] = "=FORMULA()"
            return result
        with patch.object(output, "get_all_values", side_effect=formula), self.assertRaises(ValueError):
            remove(target, "s11", "153")
        self.assertEqual(raw.values[2], first)

    def test_repair_names_updates_only_the_matching_slot_and_refreshes_search(self):
        import spreadsheet_manager as manager

        self.login()
        source = self.books["input"].worksheet("変換前_s11")
        output = self.books["output"].worksheet("出力結果_s11")
        for sheet, special_labels in ((source, ("SP1", "SP2", "SP1", "SP2")),
                                      (output, ("ASP1", "ASP2", "DSP1", "DSP2"))):
            headers = sheet.values[1]
            headers[3:7], headers[12:16] = ["A1", "A2", "A3", "A4"], ["D1", "D2", "D3", "D4"]
            headers[7:9], headers[16:18] = special_labels[:2], special_labels[2:]
        self.books["master"].worksheet("SPECIAL").append_row(["ラナ", "https://example.com/rana.png"])
        self.books["output"].worksheet("辞書").append_row(["ラナ"])
        first_row = ["2026-12-03 02:06:19", "", "Win", "ヒナ", "", "", "", "ラナ",
                     "", "", "", "Lose", "", "", "", "", "", "", "", "153", "7", "2"]
        source.append_row(first_row)
        existing = first_row.copy()
        existing[0], existing[7] = "2026-12-03 2:06:19", "ヒナ"
        output.append_row(existing)

        def batch_update(updates, **kwargs):
            self.assertEqual(updates, [{"range": "H3", "values": [["ラナ"]]}])
            self.assertEqual(kwargs["value_input_option"], "RAW")
            output.values[2][7] = updates[0]["values"][0][0]

        form = {"csrf": self.csrf, "season": "s11", "original": "ラナ", "incorrect": "ヒナ", "replacement": "ラナ"}
        route = "/admin/characters/repair"
        with patch.object(output, "batch_update", side_effect=batch_update, create=True) as write, \
             patch.object(manager._store, "client_factory", self.store.client_factory):
            preview = self.post(route, form)
            self.assertEqual(preview.status_code, 200)
            body = preview.get_data(as_text=True)
            self.assertIn("1戦・1枠", body)
            self.assertIn("ASP1", body)
            write.assert_not_called()
            form["fingerprint"] = re.search(r'name="fingerprint" value="([^"]+)"', body)[1]
            output.values[2][7] = "別の名前"
            self.assertEqual(self.post(route, form).status_code, 400)
            write.assert_not_called()
            output.values[2][7] = "ヒナ"
            self.assertEqual(self.post(route, form).status_code, 302)
            write.assert_called_once()
            cached = manager.get_output_sheet_cache("s11")[0]
        self.assertEqual(cached["ASP1"], "ラナ")
        self.assertEqual(cached["A1"], "ヒナ")
        self.assertEqual(cached["GOOD"], "7")
        self.assertEqual(cached["BAD"], "2")
        self.assertEqual(source.values[2], first_row)

    def test_missing_settings_on_a_new_host_does_not_fall_back_to_the_wrong_season(self):
        with patch.object(self.store, "public", side_effect=ConnectionError()):
            self.assertEqual(self.get("/upload").status_code, 503)

    def test_delete_form_and_history_restore_are_authenticated(self):
        self.login()
        before = self.store.characters()[0]
        form = {"csrf":self.csrf,"revision":self.revision(),"kind":"STRIKER","name":"ユウカ","base_hash":character_hash(before)}
        with patch("battlelog_admin.refresh_characters"):
            self.assertEqual(self.post("/admin/characters/delete",form).status_code,302)
        event = self.store.read(force=True)["events"][-1]
        self.assertIn("削除前のキャラを復元",self.get("/admin/history").get_data(as_text=True))
        form.update(revision=self.revision(),event=event["revision"])
        self.assertEqual(self.post("/admin/history/restore-deleted",form).status_code,302)

    def test_notice_form_updates_public_fragment_without_executing_html(self):
        self.login()
        page = self.get("/admin/notices").get_data(as_text=True)
        self.assertIn('value="both" selected', page)
        self.assertIn('name="published" value="1" checked', page)
        form = {"csrf":self.csrf,"revision":self.revision(),"date":"2026-11-03","text":"告知(test)<script>alert(1)</script>","published":"1"}
        self.assertEqual(self.post("/admin/notices/save",form).status_code,302)
        body = self.get("/notices").get_data(as_text=True)
        self.assertIn("告知（test）",body)
        self.assertIn("&lt;script&gt;",body)
        self.assertNotIn("<script>",body)

    def test_character_and_notice_updates_preserve_local_status_icons(self):
        import spreadsheet_manager as manager
        from battlelog_icons import STATUS_ICON_FILES
        self.login()
        before = self.store.characters()[0]
        record = {"勝敗": "Win", "勝敗_2": "Lose", "D1": before["name"], "日付": "2026-11-27 09:25:15"}
        with patch.object(manager, "get_striker_list_from_sheet", return_value=[{"name": before["name"], "image": before["image"]}]), \
             patch.object(manager, "get_special_list_from_sheet", return_value=[]), \
             patch.object(manager, "get_output_sheet_cache", return_value=[record]), \
             patch.object(manager, "_other_icon_cache", {key: "https://example.invalid/broken.png" for key in STATUS_ICON_FILES}), \
             patch.object(manager, "load_other_icon_cache", side_effect=AssertionError("must not fetch fixed icons")), \
             patch("battlelog_admin.refresh_characters"):
            for action in ("notice", "character"):
                with self.subTest(action=action):
                    form = {"csrf": self.csrf, "revision": self.revision()}
                    if action == "notice":
                        form.update(date="2026-11-27", text="status icons check", published="1")
                        response = self.post("/admin/notices/save", form)
                    else:
                        form.update(before, original=before["name"], range="750", cover="1", base_hash=character_hash(before))
                        response = self.post("/admin/characters/save", form)
                    self.assertEqual(response.status_code, 302)
                    home = self.get("/")
                    self.assertEqual(home.status_code, 200)
                    self.assertIn('src="/static/icons/tate.png"', home.get_data(as_text=True))
                    self.assertIn('src="/static/icons/lose.png"', home.get_data(as_text=True))

    def test_season_switch_publishes_notice_on_public_access_and_shows_history(self):
        self.login()
        self.store.prepare_season(self.revision(), "s12")
        now = datetime.now(timezone.utc)
        at = now - timedelta(hours=1)
        local_time = at.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%dT%H:%M")
        self.store.set_schedule(self.revision(), "s12", local_time, now=now - timedelta(days=1))
        response = self.get("/upload")
        self.assertEqual(response.status_code, 200)
        self.assertIn('value="s12"', response.get_data(as_text=True))
        for _ in range(2):
            body = self.get("/notices").get_data(as_text=True)
            self.assertEqual(body.count("シーズン12に更新しました。"), 1)
        history = self.get("/admin/history").get_data(as_text=True)
        self.assertIn("シーズンのお知らせ公開", history)
        self.assertIn("シーズンのお知らせ投稿開始", history)


if __name__ == "__main__":
    unittest.main()
