"""PocketBase v0.22-compatible sequential publisher.

Publishing is deliberately gated off by default. This module is designed to be
tested with a fake transport; it never logs or serializes authentication tokens.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import hashlib
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pocketbase_read import BASE_URL, get_json

PUBLISH_ENABLED = os.environ.get("SATURDAY_FUTSAL_ENABLE_PUBLISH", "false").casefold() == "true"
AUTO_ROLLBACK_ENABLED = False
TRUSTED_BASE_URL = "https://api.saturdayfutsal.com"
TEST_MODE = os.environ.get("SATURDAY_FUTSAL_TEST_MODE", "false").casefold() == "true"

def allowed_destination(base_url: str) -> bool:
    return base_url == TRUSTED_BASE_URL or (TEST_MODE and base_url.startswith("http://127.0.0.1:"))
_PUBLISH_LOCK = threading.Lock()

def plan_digest(operations: list[dict[str, Any]]) -> str:
    clean = [{k: v for k, v in op.items() if k not in {"token", "password", "secret"}} for op in operations]
    return hashlib.sha256(json.dumps(clean, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

def planned_id(prefix: str, value: str) -> str:
    return (prefix + hashlib.sha256(value.encode()).hexdigest())[:15]

class CrossProcessLock:
    def __init__(self, path: str | Path = "audit-manifests/publishing.lock"):
        self.path = Path(path); self.handle = None
    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+", encoding="utf-8")
        try:
            import msvcrt
            self.handle.seek(0); msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except (ImportError, OSError) as exc:
            self.handle.close(); self.handle = None
            raise PublishError("Another importer process is publishing") from exc
        self.handle.write(str(time.time())); self.handle.flush(); return self
    def __exit__(self, *_):
        if self.handle:
            try:
                import msvcrt
                self.handle.seek(0); msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                self.handle.close()

def build_operations(payload: dict[str, Any], validation: dict[str, Any], season_id: str, matchday_id: str | None = None) -> list[dict[str, Any]]:
    """Build the approved first-import plan without executing it."""
    operations: list[dict[str, Any]] = []
    for proposed in validation.get("proposed_players", []):
        operations.append({"kind": "create", "collection": "players", "body": {"id": planned_id("p", proposed["display_name"].casefold()), "display_name": proposed["display_name"], "status": "active"}})
    alex = next((m for m in validation.get("matches", []) if m.canonical_name == "Aleks" and m.player_id), None)
    if alex and alex.status == "rename_required":
        operations.append({"kind": "update", "collection": "players", "id": alex.player_id, "body": {"display_name": "Aleks"}, "previous": {"display_name": "Alex"}})
    if not matchday_id:
        operations.append({"kind": "create", "collection": "matchdays", "body": {"id": planned_id("m", f"{season_id}:{payload['date']}"), "season": season_id, "gameweek_number": payload["proposed_gameweek"], "date": payload["date"], "notes": "Imported from approved statistics fixture"}})
    for index, (row, match) in enumerate(zip(validation.get("normalized", []), validation.get("matches", []))):
        operations.append({"kind": "create", "collection": "appearances", "body": {"id": planned_id("a", f"{payload.get('season')}:{payload.get('date')}:{index}:{match.canonical_name}"), "matchday": matchday_id or "<created-matchday-id>", "player": match.player_id or f"<created-player:{match.canonical_name}>", "goals": row["goals"], "assists": row["assists"]}})
    return operations


class PublishError(RuntimeError):
    pass


class AmbiguousNetworkError(PublishError):
    """The server may have accepted a request, but the response was lost."""


@dataclass
class AuthSession:
    token: str
    admin_id: str
    expires_at: str | None = None

    def __repr__(self) -> str:
        return "AuthSession(token=<redacted>, admin_id=<redacted>)"


class RecoveryManifest:
    def __init__(self, directory: str | Path = "audit-manifests"):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.import_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)
        self.path = self.directory / f"{self.import_id}.json"
        self.data: dict[str, Any] = {"import_id": self.import_id, "status": "prepared", "operations": [], "created_at": datetime.now(timezone.utc).isoformat()}

    def save(self) -> None:
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def operation(self, op: dict[str, Any]) -> None:
        safe = {k: v for k, v in op.items() if k not in {"token", "password", "secret"}}
        self.data["operations"].append(safe)
        self.save()

    def update_operation(self, index: int, **values: Any) -> None:
        self.data["operations"][index].update(values)
        self.save()

    def prepare(self, plan: list[dict[str, Any]]) -> None:
        self.data["approved_plan"] = [{k: v for k, v in op.items() if k not in {"token", "password", "secret"}} for op in plan]
        self.save()

def incomplete_manifests(directory: str | Path = "audit-manifests") -> list[Path]:
    directory = Path(directory)
    if not directory.exists(): return []
    incomplete = []
    for path in directory.glob("*.json"):
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("status") in {"in_progress", "failed", "ambiguous", "reconciled", "rollback_failed"}: incomplete.append(path)
        except (OSError, ValueError):
            continue
    return incomplete


class PocketBaseWriter:
    """Adapter boundary for the v0.22 REST API; transport is injectable in tests."""

    def __init__(self, session: AuthSession, base_url: str = BASE_URL, transport: Callable[..., dict] | None = None):
        self.session, self.base_url, self.transport = session, base_url.rstrip("/"), transport
        self._request_count = 0

    def assert_trusted_destination(self) -> None:
        if not allowed_destination(self.base_url):
            raise PublishError("Publishing destination is not the trusted production PocketBase URL")

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        self._request_count += 1
        fail_after = os.environ.get("SATURDAY_FUTSAL_TEST_FAIL_AFTER") if TEST_MODE else None
        if fail_after and self._request_count > int(fail_after): raise TimeoutError("isolated test failure")
        if self.transport:
            return self.transport(method, path, body)
        import ssl
        from urllib.request import Request, urlopen
        data = json.dumps(body).encode() if body is not None else None
        request = Request(self.base_url + path, data=data, method=method, headers={"Accept": "application/json", "Content-Type": "application/json", "Authorization": self.session.token})
        with urlopen(request, timeout=20, context=ssl.create_default_context()) as response:
            raw=response.read()
            return json.loads(raw.decode()) if raw else {}

    def create(self, collection: str, body: dict) -> dict: return self._request("POST", f"/api/collections/{collection}/records", body)
    def update(self, collection: str, record_id: str, body: dict) -> dict: return self._request("PATCH", f"/api/collections/{collection}/records/{record_id}", body)
    def delete(self, collection: str, record_id: str) -> dict: return self._request("DELETE", f"/api/collections/{collection}/records/{record_id}")
    def get(self, collection: str, record_id: str) -> dict: return self._request("GET", f"/api/collections/{collection}/records/{record_id}")


def authenticate(email: str, password: str, request: Callable[[str, dict], dict] | None = None) -> AuthSession:
    """Authenticate against PocketBase v0.22.26's legacy admin endpoint."""
    if not email or not password:
        raise PublishError("Administrator email and password are required")
    if not allowed_destination(BASE_URL):
        raise PublishError("Authentication destination is not the trusted production PocketBase URL")
    if request is None:
        request = lambda path, body: _auth_request(path, body)
    try:
        response = request("/api/admins/auth-with-password", {"identity": email, "password": password})
    except Exception as exc:
        raise PublishError("Administrator authentication request failed") from exc
    token = response.get("token")
    record = response.get("record") or response.get("admin") or {}
    if not token:
        raise PublishError("Administrator authentication failed")
    return AuthSession(token=token, admin_id=str(record.get("id", "unknown")), expires_at=record.get("updated"))


def _auth_request(path: str, body: dict) -> dict:
    import ssl
    from urllib.request import Request, urlopen
    request = Request(BASE_URL + path, data=json.dumps(body).encode(), method="POST", headers={"Accept": "application/json", "Content-Type": "application/json"})
    with urlopen(request, timeout=20, context=ssl.create_default_context()) as response:
        return json.loads(response.read().decode())


@dataclass
class SequentialPublisher:
    writer: PocketBaseWriter
    manifest: RecoveryManifest
    reconcile: Callable[[dict[str, Any]], dict[str, Any]]
    created: list[dict[str, str]] = field(default_factory=list)
    modified: list[dict[str, Any]] = field(default_factory=list)
    created_by_name: dict[str, str] = field(default_factory=dict)
    created_matchday_id: str | None = None
    last_executed_body: dict[str, Any] = field(default_factory=dict)
    lock_path: str | Path = "audit-manifests/publishing.lock"

    def publish(self, operations: list[dict[str, Any]], *, backup_confirmed: bool, explicit_confirmation: bool) -> dict[str, Any]:
        if not PUBLISH_ENABLED: raise PublishError("Publishing is disabled by configuration")
        self.writer.assert_trusted_destination()
        if not backup_confirmed or not explicit_confirmation: raise PublishError("Recent backup and explicit change confirmation are required")
        if incomplete_manifests(self.manifest.directory) and self.manifest.path not in incomplete_manifests(self.manifest.directory): raise PublishError("Incomplete recovery manifest requires review before publishing")
        if not _PUBLISH_LOCK.acquire(blocking=False): raise PublishError("Another publishing operation is already running")
        try:
          with CrossProcessLock(self.lock_path):
            self.manifest.data["status"] = "in_progress"; self.manifest.save()
            self.manifest.prepare(operations)
            for index, op in enumerate(operations):
                self.manifest.operation({"index": index, "kind": op["kind"], "collection": op["collection"], "record_id": op.get("id") or op.get("body", {}).get("id"), "status": "intent"})
                try:
                    result = self._execute(op)
                except TimeoutError as exc:
                    reconciliation = self.reconcile(op)
                    if reconciliation.get("accepted"):
                        result = reconciliation["record"]
                    else:
                        self.manifest.data["status"] = "ambiguous"; self.manifest.save(); raise AmbiguousNetworkError(f"Operation {index + 1} outcome is ambiguous") from exc
                except Exception:
                    self.manifest.data["status"] = "failed"; self.manifest.save(); raise
                self.manifest.update_operation(index, record_id=result.get("id"), status="succeeded", body=self.last_executed_body)
                if op["kind"] == "create": self.created.append({"collection": op["collection"], "id": result["id"], "fingerprint": {k: v for k, v in op.get("body", {}).items() if k in {"display_name", "status", "matchday", "player", "goals", "assists", "team"}}})
                if op["collection"] == "players" and op["kind"] == "create" and op["body"].get("display_name"): self.created_by_name[str(op["body"]["display_name"]).casefold()] = result["id"]
                if op["collection"] == "matchdays" and op["kind"] == "create": self.created_matchday_id = result["id"]
                if op["kind"] == "update": self.modified.append({"collection": op["collection"], "id": op["id"], "previous": op.get("previous", {})})
            self.manifest.data["status"] = "published"; self.manifest.save(); return self.manifest.data
        except Exception:
            raise
        finally: _PUBLISH_LOCK.release()

    def _execute(self, op: dict[str, Any]) -> dict[str, Any]:
        body = dict(op.get("body", {}))
        if body.get("matchday") == "<created-matchday-id>": body["matchday"] = self.created_matchday_id
        if isinstance(body.get("player"), str) and body["player"].startswith("<created-player:"):
            name = body["player"][16:-1].casefold(); body["player"] = self.created_by_name.get(name)
        self.last_executed_body = body
        if op["kind"] == "create":
            if op["collection"] == "appearances" and not body.get("matchday"): raise PublishError("Created matchday ID is unavailable")
            if op["collection"] == "appearances" and not body.get("player"): raise PublishError("Created player ID is unavailable")
            return self.writer.create(op["collection"], body)
        if op["kind"] == "update": return self.writer.update(op["collection"], op["id"], op["body"])
        raise PublishError(f"Unsupported operation: {op['kind']}")

    def rollback(self) -> dict[str, Any]:
        if not AUTO_ROLLBACK_ENABLED:
            self.manifest.data["status"] = "manual_recovery_required"
            self.manifest.data["recovery_note"] = "Automatic rollback is disabled. Review the persisted operation report manually."
            self.manifest.save()
            raise PublishError("Automatic rollback is disabled; manual recovery is required")
        failures = []
        for item in reversed(self.created):
            try:
                current = self.writer.get(item["collection"], item["id"])
                if any(current.get(k) != v for k, v in item["fingerprint"].items()):
                    failures.append(f"skip delete {item['collection']}/{item['id']}: ownership changed")
                    continue
                self.writer.delete(item["collection"], item["id"])
            except Exception as exc: failures.append(f"delete {item['collection']}/{item['id']}: {exc.__class__.__name__}")
        for item in reversed(self.modified):
            try: self.writer.update(item["collection"], item["id"], item["previous"])
            except Exception as exc: failures.append(f"restore {item['collection']}/{item['id']}: {exc.__class__.__name__}")
        self.manifest.data["status"] = "rollback_failed" if failures else "rolled_back"
        self.manifest.data["rollback_failures"] = failures; self.manifest.save()
        return self.manifest.data

def reconcile_create(writer: PocketBaseWriter, collection: str, record_id: str, expected: dict[str, Any]) -> dict[str, Any]:
    """Reconcile an ambiguous create without retrying it."""
    try:
        record = writer.get(collection, record_id)
    except Exception as exc:
        return {"accepted": False, "uncertain": True, "reason": exc.__class__.__name__}
    comparable = {k: v for k, v in expected.items() if k in {"id", "display_name", "status", "season", "gameweek_number", "date", "matchday", "player", "goals", "assists", "team"}}
    if record.get("id") == record_id and all(record.get(k) == v for k, v in comparable.items() if k != "id"):
        return {"accepted": True, "record": record}
    return {"accepted": False, "uncertain": False, "record": record}

def verify_import(records: dict[str, list[dict[str, Any]]], payload: dict[str, Any], player_ids: dict[str, str], matchday_id: str) -> dict[str, Any]:
    apps = [a for a in records.get("appearances", []) if a.get("matchday") == matchday_id]
    keys = {(a.get("matchday"), a.get("player")) for a in apps}
    expected = {player_ids[name.casefold()]: (row["goals"], row["assists"]) for row in payload["attendance"] for name in [row["name"]]}
    actual = {a.get("player"): (a.get("goals", 0), a.get("assists", 0)) for a in apps}
    expected_count = len(payload.get("attendance", []))
    return {"ok": len(apps) == expected_count and len(keys) == expected_count and all(actual.get(pid) == stats for pid, stats in expected.items()), "appearance_count": len(apps), "unique_keys": len(keys), "goals": sum(a.get("goals", 0) for a in apps), "assists": sum(a.get("assists", 0) for a in apps)}

def recover_rollback(manifest_path: str | Path, writer: PocketBaseWriter, *, approved: bool) -> dict[str, Any]:
    if not approved: raise PublishError("Explicit recovery approval is required")
    path = Path(manifest_path); data = json.loads(path.read_text(encoding="utf-8")); plan = data.get("approved_plan", [])
    pub = SequentialPublisher(writer, RecoveryManifest(path.parent), lambda op: {"accepted": False})
    for item in data.get("operations", []):
        if item.get("status") != "succeeded": continue
        if item.get("kind") == "update":
            pub.modified.append({"collection": item["collection"], "id": item["record_id"], "previous": {"display_name": "Alex"}})
            continue
        if item.get("kind") != "create": continue
        plan_item = next((op for op in plan if op.get("collection") == item.get("collection") and op.get("body", {}).get("id") == item.get("record_id")), None)
        if plan_item:
            persisted_body=item.get("body") or plan_item.get("body", {})
            pub.created.append({"collection": item["collection"], "id": item["record_id"], "fingerprint": {k: v for k, v in persisted_body.items() if k in {"display_name", "status", "matchday", "player", "goals", "assists", "team"}}})
    return pub.rollback()

def reconcile_manifest(manifest_path: str | Path, writer: PocketBaseWriter, *, approved: bool) -> dict[str, Any]:
    if not approved: raise PublishError("Explicit recovery approval is required")
    path = Path(manifest_path); data = json.loads(path.read_text(encoding="utf-8")); unresolved = []
    for op in data.get("operations", []):
        if op.get("status") != "intent" or not op.get("record_id"): continue
        try:
            record = writer.get(op["collection"], op["record_id"])
            op["reconciliation"] = "accepted" if record.get("id") == op["record_id"] else "not_found"
            op["status"] = "succeeded" if op["reconciliation"] == "accepted" else "uncertain"
            if op["status"] == "uncertain": unresolved.append(op["index"])
        except Exception as exc:
            op["reconciliation"] = "unavailable"; op["status"] = "uncertain"; op["error"] = exc.__class__.__name__; unresolved.append(op["index"])
    data["status"] = "ambiguous" if unresolved else "reconciled"; data["unresolved"] = unresolved
    temp=path.with_suffix(".tmp"); temp.write_text(json.dumps(data, indent=2), encoding="utf-8"); temp.replace(path); return data
