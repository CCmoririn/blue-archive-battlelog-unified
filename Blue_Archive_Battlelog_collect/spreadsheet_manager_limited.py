"""Amaneku reads the public master, with a private submission store."""
import spreadsheet_manager as general
from battlelog_amaneku import circle as _store, combined
from battlelog_icons import status_icon_url

get_striker_list_from_sheet = general.get_striker_list_from_sheet
get_special_list_from_sheet = general.get_special_list_from_sheet
update_spreadsheet = _store.insert
fetch_latest_output_row_as_dict = _store.fetch
append_battlelog_row_from_api = _store.append
get_output_sheet_cache = combined


def get_other_icon(key):
    return status_icon_url(key, "limited.static") or general.get_other_icon(key)


def search_battlelog_output_sheet(query, search_side, season=None, only_limited=False, ranges=None, covers=None):
    return general.search_rows(combined(season, only_limited), query, search_side, False, ranges, covers)


def get_latest_loser_teams(n=5, season=None, only_limited=False):
    striker_list = get_striker_list_from_sheet()
    special_list = get_special_list_from_sheet()
    char_image_map = {c["name"]: c["image"] for c in striker_list + special_list}

    side_icon_map = {
        "attack": get_other_icon("攻撃側"),
        "defense": get_other_icon("防衛側"),
    }
    lose_icon = get_other_icon("負け")

    logs = combined(season, only_limited)
    if only_limited:
        logs = [row for row in logs if row.get("source") == "限定"]
    result = []

    for row in logs:
        team = None
        side = None
        if row.get("勝敗", "") == "Lose":
            side = "attack"
            chars = [row.get(f"A{i+1}", "") for i in range(4)] + [row.get("ASP1", ""), row.get("ASP2", "")]
        elif row.get("勝敗_2", "") == "Lose":
            side = "defense"
            chars = [row.get(f"D{i+1}", "") for i in range(4)] + [row.get("DSP1", ""), row.get("DSP2", "")]
        if side:
            char_objs = []
            for name in chars:
                char_objs.append({
                    "name": name,
                    "image_url": char_image_map.get(name, ""),
                })
            team = {
                "side": side,
                "side_icon": side_icon_map.get(side, ""),
                "lose_icon": lose_icon,
                "characters": char_objs,
                "date": row.get("日付", ""),
                "source": row.get("source", ""),
            }
            result.append(team)
        if len(result) >= n:
            break
    return result

# =========================
# ▲▲▲ ここまで新規追加 ▲▲▲
# =========================
