"""Pure validation and matching logic for the local dry-run importer."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any

ALIASES = {"alex": "Aleks", "aleks": "Aleks", "daniel": "Dani Lee", "dani lee": "Dani Lee"}

@dataclass(frozen=True)
class PlayerMatch:
    input_name: str
    canonical_name: str
    player_id: str | None
    status: str
    message: str = ""

def canonical_name(name: str) -> str:
    clean = " ".join(str(name).strip().split())
    return ALIASES.get(clean.casefold(), clean)

def match_players(names: list[str], players: list[dict[str, Any]]) -> list[PlayerMatch]:
    by_name: dict[str, list[dict[str, Any]]] = {}
    for player in players:
        by_name.setdefault(str(player.get("display_name", "")).casefold(), []).append(player)
    result = []
    for raw in names:
        canonical = canonical_name(raw)
        matches = by_name.get(canonical.casefold(), [])
        if canonical == "Aleks" and not matches:
            matches = by_name.get("alex", [])
        if len(matches) == 1:
            p = matches[0]
            status = "rename_required" if canonical == "Aleks" and p.get("display_name") == "Alex" else "matched"
            result.append(PlayerMatch(raw, canonical, p.get("id"), status, "Existing player"))
        elif not matches:
            result.append(PlayerMatch(raw, canonical, None, "unknown", "No exact record found"))
        else:
            result.append(PlayerMatch(raw, canonical, None, "ambiguous", "Multiple exact records found"))
    return result

def aggregate(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {"attendance": len(rows), "goals": sum(row["goals"] for row in rows), "assists": sum(row["assists"] for row in rows)}

def approved_new_names(payload: dict[str, Any]) -> set[str]:
    """Canonical names explicitly authorised for creation in this import."""
    values = payload.get("approved_new_players", [])
    return {canonical_name(value).casefold() for value in values if isinstance(value, str) and value.strip()}

def approval_requirements(operations: list[dict[str, Any]]) -> dict[str, list[Any]]:
    return {
        "player_creations": [op["body"].get("display_name", "") for op in operations if op.get("kind") == "create" and op.get("collection") == "players"],
        "renames": [(op.get("previous", {}).get("display_name", ""), op.get("body", {}).get("display_name", "")) for op in operations if op.get("kind") == "update" and op.get("collection") == "players"],
        "matchday_creations": [(op.get("body", {}).get("gameweek_number"), op.get("body", {}).get("date", "")) for op in operations if op.get("kind") == "create" and op.get("collection") == "matchdays"],
    }

def reset_import_state(state: dict[str, Any], content_hash: str) -> bool:
    if state.get("_import_content_hash") == content_hash:
        return False
    state["_import_content_hash"] = content_hash
    for key in ("result", "published_manifest", "approve_players", "approve_renames", "approve_matchday", "backup_ok", "final_ok", "confirm_gameweek"):
        state.pop(key, None)
    return True

def validate_fixture(payload: dict[str, Any], players: list[dict[str, Any]], matchdays: list[dict[str, Any]], appearances: list[dict[str, Any]]) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    rows = payload.get("attendance") if isinstance(payload.get("attendance"), list) else []
    if not rows: errors.append("attendance must be a non-empty list")
    seen: set[str] = set(); normalized = []
    for row in rows:
        if not isinstance(row, dict): errors.append("Each attendance entry must be an object"); continue
        name = str(row.get("name", "")).strip(); key = canonical_name(name).casefold()
        if not name: errors.append("Attendance entry has no name"); continue
        if key in seen: errors.append(f"Duplicate attendance entry: {name}")
        seen.add(key)
        for field in ("goals", "assists"):
            value = row.get(field, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0: errors.append(f"{name}: {field} must be a non-negative integer")
        normalized.append({"name": name, "goals": row.get("goals", 0), "assists": row.get("assists", 0)})
    matches = match_players([r["name"] for r in normalized], players)
    proposed_players = []
    approved_new = approved_new_names(payload)
    for match in matches:
        is_approved_creation = match.status == "unknown" and match.canonical_name.casefold() in approved_new
        if match.status in {"unknown", "ambiguous"} and not is_approved_creation: errors.append(f"{match.input_name}: {match.message}; manual review required")
        if match.status == "unknown": proposed_players.append({"display_name": match.canonical_name, "status": "approved_proposed" if is_approved_creation else "proposed_only"})
        if match.status == "rename_required": warnings.append("Alex record requires proposed rename to Aleks; no rename will be performed")
    target_date = payload.get("date"); season = str(payload.get("season_id", payload.get("season", "")))
    existing = [m for m in matchdays if str(m.get("date", ""))[:10] == target_date and str(m.get("season")) == season]
    if len(existing) > 1: errors.append("Multiple matchdays exist for the same season/date")
    if existing:
        md = existing[0]; md_apps = [a for a in appearances if a.get("matchday") == md.get("id")]
        if md_apps: errors.append(f"Existing matchday is populated ({len(md_apps)} appearances); import blocked")
        else: warnings.append("Existing matchday has zero appearances and may be imported")
    elif payload.get("confirmed_gameweek") != payload.get("proposed_gameweek"):
        warnings.append("Missing matchday requires explicit gameweek confirmation")
    return {"errors": errors, "warnings": warnings, "normalized": normalized, "matches": matches, "proposed_players": proposed_players, "totals": aggregate(normalized), "existing_matchday": existing[0] if existing else None, "can_publish": False}
