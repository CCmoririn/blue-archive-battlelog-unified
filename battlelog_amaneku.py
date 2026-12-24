"""Private, season-scoped storage for the Amaneku circle."""
import hashlib
import hmac
import os
from difflib import get_close_matches

from gspread.exceptions import WorksheetNotFound

from battlelog_admin_store import public_settings, season_key, store
from battlelog_name_repair import SLOTS, normalize
from battlelog_safety import file_lock
from battlelog_storage import SheetStore, canonical_rows, parse_date, records_from_values


def private_prefix():
    secret = os.environ["BATTLELOG_ADMIN_SESSION_KEY"].encode()
    return "/" + hmac.new(secret, b"amaneku-url-v1", hashlib.sha256).hexdigest()[:32]


BOOK = "BATTLELOG_ADMIN_SHEET_ID"
RAW = "あまねく_変換前_"
OUTPUT = "あまねく_出力結果_"


def settings():
    current, seasons = public_settings()
    available = [s for s in seasons if int(season_key(s["key"])[1:]) >= 12]
    if current not in {s["key"] for s in available}:
        from werkzeug.exceptions import ServiceUnavailable
        raise ServiceUnavailable()
    return current, available


def private_key():
    key = os.environ.get(BOOK)
    if not key or key in (os.getenv("OUTPUT_SHEET_ID"), os.getenv("CHARDATA_SHEET_ID"),
                          os.getenv("OUTPUT_SHEET_ID_limited"), os.getenv("BATTLELOG_SHEET_ID_limited")):
        raise RuntimeError("Private management spreadsheet required")
    return key


def headers(output):
    names = ["日付", "プレイヤー名", "勝敗"] + [""] * 7 + ["プレイヤー名", "勝敗"] + [""] * 7 + ["ID", "GOOD", "BAD"]
    for index, pair in SLOTS.items():
        names[index] = pair[int(output)]
    return names


def prepare(admin, season, create=True):
    if int(season_key(season)[1:]) < 12:
        raise ValueError("あまねく限定版はシーズン12から利用できます。")
    book = admin.book(private_key())
    for prefix in (RAW, OUTPUT):
        title = prefix + season
        expected = headers(prefix == OUTPUT)
        try:
            sheet = book.worksheet(title)
        except WorksheetNotFound:
            if not create:
                raise ValueError("限定版のシートを準備してください。")
            sheet = book.add_worksheet(title, rows=1000, cols=22)
        if create and not sheet.get("A1:V3"):
            sheet.update("A1", [[title], expected], value_input_option="RAW")
        if sheet.row_values(2) != expected:
            raise ValueError("限定版のシートの見出しを確認してください。")


def convert(fields, dictionary):
    names = {normalize(name): name for name in dictionary if name}
    if not names:
        raise ValueError("変換辞書が空です。")
    result = list(fields)
    for index in SLOTS:
        value = normalize(fields[index])
        if value and value not in names:
            matches = get_close_matches(value, names, n=1, cutoff=0.6)
            if matches:
                value = matches[0]
        result[index] = names.get(value, value)
    return result


class CircleStore(SheetStore):
    def __init__(self):
        super().__init__(".battlelog_runtime/amaneku", None, [], BOOK, BOOK, settings_provider=settings)

    def sheet(self, env, title):
        return store.sheet(private_key(), "あまねく_" + title)

    def refresh(self, season=None):
        season = self.season(season)
        with file_lock("sheets"):
            values = self.sheet(BOOK, "出力結果_" + season).get_all_values()
            if len(values) < 2 or values[1] != headers(True):
                raise ValueError("限定版の出力シートを確認してください。")
            rows = canonical_rows(records_from_values(values))
            for row in rows:
                row["source"] = "限定"
            rows.sort(key=parse_date, reverse=True)
            self.save(season, rows)
            return rows

    def insert(self, data, season=None):
        season = self.season(season)
        if len(data) != 18:
            raise ValueError("登録内容を確認してください。")
        with file_lock("sheets"):
            raw = self.sheet(BOOK, "変換前_" + season)
            output = self.sheet(BOOK, "出力結果_" + season)
            if raw.row_values(2) != headers(False) or output.row_values(2) != headers(True):
                raise ValueError("限定版のシートの見出しを確認してください。")
            identifiers = [int(v) for sheet in (raw, output) for v in sheet.col_values(20)[2:] if v]
            row_id = str(max(identifiers, default=0) + 1)
            original = list(data) + ["", row_id, "0", "0"]
            original[1] = original[10] = ""
            dictionary = store.sheet(os.environ["OUTPUT_SHEET_ID"], "辞書").col_values(1)
            converted = convert(original, dictionary)
            # One atomic Sheets transaction keeps original and output IDs together.
            requests = []
            for sheet, row in ((raw, original), (output, converted)):
                requests.append({"insertDimension": {"range": {
                    "sheetId": sheet.id, "dimension": "ROWS", "startIndex": 2, "endIndex": 3}}})
                requests.append({"updateCells": {
                    "start": {"sheetId": sheet.id, "rowIndex": 2, "columnIndex": 0},
                    "rows": [{"values": [{"userEnteredValue": {"stringValue": str(v)}} for v in row]}],
                    "fields": "userEnteredValue"}})
            store.book(private_key()).batch_update({"requests": requests})
            return row_id


circle = CircleStore()


def combined(season=None, only_limited=False):
    import spreadsheet_manager as general
    season = circle.season(season)
    rows = [dict(row, source="限定") for row in circle.get(season)]
    if not only_limited:
        rows.extend(dict(row, source="一般") for row in general.get_output_sheet_cache(season))
    return sorted(rows, key=parse_date, reverse=True)
