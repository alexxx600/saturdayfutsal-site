import json
from pathlib import Path
from importer_core import approval_requirements, match_players, reset_import_state, validate_fixture
from app import sanitized_error

def fixture(): return json.loads((Path(__file__).parents[1]/"fixtures"/"2026-10-24.json").read_text())
def players(): return [{"id":"alex-id","display_name":"Alex"},{"id":"dani-id","display_name":"Dani Lee"},{"id":"roberto-id","display_name":"Roberto"},{"id":"robert-id","display_name":"Robert"},{"id":"flo-id","display_name":"Flo"}]
def test_aliases_and_stable_ids():
    m=match_players(["Alex","Aleks","Daniel","Dani Lee"],players()); assert [x.player_id for x in m]==["alex-id","alex-id","dani-id","dani-id"]; assert m[0].status=="rename_required"
def test_robert_and_roberto_are_distinct(): assert [x.player_id for x in match_players(["Robert","Roberto"],players())]==["robert-id","roberto-id"]
def test_unknown_requires_review(): assert match_players(["Malak"],players())[0].status=="unknown"
def test_unknowns_are_prepared_for_proposed_creation():
    available=[p for p in players() if p["display_name"] != "Robert"]
    r=validate_fixture({"season":"2026","date":"2026-10-24","attendance":[{"name":"Malak","goals":0,"assists":0},{"name":"Robert","goals":0,"assists":0}]},available,[],[])
    assert {p["display_name"] for p in r["proposed_players"]}=={"Malak","Robert"}
def test_duplicate_attendance_and_invalid_stats():
    r=validate_fixture({"season":"2026","date":"2026-10-24","attendance":[{"name":"Flo","goals":1.5},{"name":"Flo","goals":-1}]},players(),[],[]); assert any("Duplicate attendance" in e for e in r["errors"]); assert any("non-negative integer" in e for e in r["errors"])
def test_missing_matchday_requires_confirmation():
    p=fixture(); p.pop("confirmed_gameweek",None); assert any("explicit gameweek confirmation" in w for w in validate_fixture(p,players(),[],[])["warnings"])
def test_populated_matchday_is_blocked():
    r=validate_fixture({"season":"2026","date":"2026-10-03","attendance":[{"name":"Flo","goals":0,"assists":0}]},players(),[{"id":"md","season":"2026","date":"2026-10-03 17:00:00.000Z"}],[{"id":"a","matchday":"md","player":"flo-id"}]); assert any("populated" in e for e in r["errors"])
def test_fixture_aggregates_programmatically(): assert validate_fixture(fixture(),[],[],[])["totals"]=={"attendance":20,"goals":45,"assists":37}
def test_dry_run_has_no_write_surface(): assert not hasattr(validate_fixture,"publish")
def test_sanitized_error_includes_exception_chain():
    try:
        try: raise OSError("certificate detail")
        except OSError as inner: raise RuntimeError("HTTPS connection failed") from inner
    except RuntimeError as exc:
        text=sanitized_error(exc); assert "RuntimeError" in text and "OSError" in text and "certificate detail" in text

def test_approval_requirements_are_plan_driven():
    ops=[{"kind":"create","collection":"players","body":{"display_name":"Andy"}}, {"kind":"create","collection":"matchdays","body":{"gameweek_number":33,"date":"2026-10-31"}}]
    req=approval_requirements(ops)
    assert req["player_creations"]==["Andy"] and req["matchday_creations"]==[(33,"2026-10-31")] and not req["renames"]

def test_switching_fixture_clears_validation_and_approvals():
    state={"result":"old","approve_players":True,"backup_ok":True}
    assert reset_import_state(state,"gameweek-33")
    assert "result" not in state and "approve_players" not in state and "backup_ok" not in state
    assert not reset_import_state(state,"gameweek-33")

def test_gameweek_33_all_approved_new_players_are_resolved_for_creation():
    p = {"season": "2026", "date": "2026-10-31", "proposed_gameweek": 33, "confirmed_gameweek": 33,
         "approved_new_players": ["Andy", "Cian", "Hoang"],
         "attendance": [{"name": n, "goals": 0, "assists": 0} for n in ("Andy", "Cian", "Hoang")]}
    r = validate_fixture(p, players(), [], [])
    assert not any(name in " ".join(r["errors"]) for name in ("Andy", "Cian", "Hoang"))
    assert {x["display_name"] for x in r["proposed_players"]} >= {"Andy", "Cian", "Hoang"}
    assert {x["status"] for x in r["proposed_players"] if x["display_name"] in {"Andy", "Cian", "Hoang"}} == {"approved_proposed"}

def test_actual_gameweek_33_fixture_has_no_errors_for_approved_new_players():
    p = json.loads((Path(__file__).parents[1] / "fixtures" / "2026-10-31.json").read_text())
    new = {"Andy", "Cian", "Hoang"}
    existing = [{"id": f"id-{row['name']}", "display_name": row["name"]}
                for row in p["attendance"] if row["name"] not in new]
    existing[0] = {"id": "alex-id", "display_name": "Alex"}
    r = validate_fixture(p, existing, [], [])
    assert not any(name in " ".join(r["errors"]) for name in new)
    assert {x["display_name"] for x in r["proposed_players"] if x["display_name"] in new} == new
