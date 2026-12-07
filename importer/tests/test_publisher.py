import json
from pathlib import Path

import pytest

import publisher
from publisher import AuthSession, AmbiguousNetworkError, CrossProcessLock, PocketBaseWriter, PublishError, RecoveryManifest, SequentialPublisher, authenticate, build_operations, plan_digest, reconcile_create, reconcile_manifest, recover_rollback, verify_import


def test_auth_success_and_failure():
    ok = authenticate("admin@example.test", "secret", lambda p, b: {"token": "private-token", "record": {"id": "admin"}})
    assert ok.admin_id == "admin" and ok.token == "private-token"
    with pytest.raises(PublishError): authenticate("admin@example.test", "bad", lambda p, b: {})


def test_auth_token_not_in_repr_or_manifest(tmp_path):
    session = AuthSession("super-secret-token", "admin")
    assert "super-secret-token" not in repr(session)
    manifest = RecoveryManifest(tmp_path); manifest.operation({"kind": "create", "token": session.token, "status": "succeeded"})
    assert session.token not in manifest.path.read_text()


def fixture_and_validation():
    payload = json.loads((Path(__file__).parents[1] / "fixtures" / "2026-10-24.json").read_text())
    validation = {"normalized": payload["attendance"], "matches": [], "proposed_players": [{"display_name": "Robert"}, {"display_name": "Malak"}]}
    return payload, validation


def test_operation_plan_has_24_operations():
    payload, validation = fixture_and_validation()
    validation["matches"] = [type("M", (), {"canonical_name": r["name"], "player_id": f"id-{i}", "status": "matched"})() for i, r in enumerate(payload["attendance"])]
    validation["matches"][0].status = "rename_required"
    assert len(build_operations(payload, validation, "season-id")) == 24
    creates= [op for op in build_operations(payload, validation, "season-id") if op["kind"] == "create"]
    assert all(op["body"].get("id") for op in creates)


def test_sequential_success_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "PUBLISH_ENABLED", True)
    calls = []
    def transport(method, path, body):
        calls.append((method, path));
        if method == "GET": return {"id": "id-1", "display_name": "Malak"}
        return {"id": f"id-{len(calls)}"}
    writer = PocketBaseWriter(AuthSession("token", "admin"), transport=transport)
    pub = SequentialPublisher(writer, RecoveryManifest(tmp_path), lambda op: {"accepted": False})
    result = pub.publish([{"kind": "create", "collection": "players", "body": {"display_name": "Malak"}}], backup_confirmed=True, explicit_confirmation=True)
    assert result["status"] == "published"
    with pytest.raises(PublishError): pub.rollback()
    assert pub.manifest.data["status"] == "manual_recovery_required"


def test_publish_disabled_by_default(monkeypatch):
    monkeypatch.setattr(publisher, "PUBLISH_ENABLED", False)
    pub = SequentialPublisher(PocketBaseWriter(AuthSession("token", "admin"), transport=lambda *a: {}), RecoveryManifest(), lambda op: {})
    with pytest.raises(PublishError): pub.publish([], backup_confirmed=True, explicit_confirmation=True)


def test_timeout_reconciliation_and_ambiguous(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "PUBLISH_ENABLED", True)
    def fail(*args): raise TimeoutError("timed out")
    pub = SequentialPublisher(PocketBaseWriter(AuthSession("token", "admin"), transport=fail), RecoveryManifest(tmp_path), lambda op: {"accepted": False})
    with pytest.raises(AmbiguousNetworkError): pub.publish([{"kind": "create", "collection": "players", "body": {}}], backup_confirmed=True, explicit_confirmation=True)
    assert pub.manifest.data["status"] == "ambiguous"


def test_rollback_failure_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "PUBLISH_ENABLED", True)
    calls = 0
    def transport(method, path, body):
        nonlocal calls; calls += 1
        if method == "DELETE": raise RuntimeError("delete failed")
        if method == "GET": return {"id": "created", "display_name": "Malak"}
        return {"id": "created"}
    pub = SequentialPublisher(PocketBaseWriter(AuthSession("token", "admin"), transport=transport), RecoveryManifest(tmp_path), lambda op: {})
    pub.publish([{"kind": "create", "collection": "players", "body": {}}], backup_confirmed=True, explicit_confirmation=True)
    with pytest.raises(PublishError): pub.rollback()
    assert pub.manifest.data["status"] == "manual_recovery_required"

def test_rollback_skips_changed_record(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "PUBLISH_ENABLED", True)
    def transport(method, path, body):
        if method == "GET": return {"id": "created", "display_name": "Changed"}
        return {"id": "created"}
    pub = SequentialPublisher(PocketBaseWriter(AuthSession("token", "admin"), transport=transport), RecoveryManifest(tmp_path), lambda op: {})
    pub.publish([{"kind": "create", "collection": "players", "body": {"display_name": "Malak"}}], backup_confirmed=True, explicit_confirmation=True)
    with pytest.raises(PublishError): pub.rollback()
    assert pub.manifest.data["status"] == "manual_recovery_required"

def test_plan_digest_changes_when_operation_changes():
    assert plan_digest([{"kind":"create","collection":"players","body":{"display_name":"A"}}]) != plan_digest([{"kind":"create","collection":"players","body":{"display_name":"B"}}])

def test_every_create_operation_has_preallocated_id_and_appearance_ids():
    payload, validation = fixture_and_validation()
    validation["matches"] = [type("M", (), {"canonical_name": r["name"], "player_id": f"id-{i}", "status": "matched"})() for i, r in enumerate(payload["attendance"])]
    validation["matches"][0].status = "rename_required"
    ops = build_operations(payload, validation, "season-id")
    creates = [op for op in ops if op["kind"] == "create"]
    assert len(creates) == 23
    assert all(op["body"].get("id") for op in creates)
    assert len({op["body"]["id"] for op in creates}) == 23
    assert all(op["body"].get("id") for op in creates if op["collection"] == "appearances")

def test_manifest_intent_persists_body_id_before_write(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "PUBLISH_ENABLED", True)
    seen = []
    manifest = RecoveryManifest(tmp_path)
    def transport(method, path, body):
        seen.append(json.loads(manifest.path.read_text())["operations"][-1]["status"])
        return {"id": body["id"]}
    pub = SequentialPublisher(PocketBaseWriter(AuthSession("t", "a"), transport=transport), manifest, lambda op: {})
    pub.publish([{"kind":"create","collection":"players","body":{"id":"p00000000000001","display_name":"X","status":"active"}}], backup_confirmed=True, explicit_confirmation=True)
    assert seen == ["intent"]
    data=json.loads(manifest.path.read_text()); assert data["operations"][0]["record_id"]=="p00000000000001" and data["operations"][0]["status"]=="succeeded"

def test_restart_reconciliation_pending_exists_and_missing(tmp_path):
    class W:
        def __init__(self, record): self.record=record
        def get(self, collection, record_id):
            if self.record is None: raise RuntimeError("not found")
            return self.record
    manifest=RecoveryManifest(tmp_path); manifest.operation({"index":0,"kind":"create","collection":"players","record_id":"p00000000000001","status":"intent"}); manifest.data["status"]="ambiguous"; manifest.save()
    assert reconcile_manifest(manifest.path, W({"id":"p00000000000001"}), approved=True)["status"]=="reconciled"
    manifest=RecoveryManifest(tmp_path); manifest.operation({"index":0,"kind":"create","collection":"players","record_id":"p00000000000002","status":"intent"}); manifest.data["status"]="ambiguous"; manifest.save()
    result=reconcile_manifest(manifest.path, W(None), approved=True); assert result["status"]=="ambiguous" and result["unresolved"]==[0]

def test_rollback_uses_persisted_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "PUBLISH_ENABLED", True)
    manifest=RecoveryManifest(tmp_path); manifest.data["approved_plan"]=[{"kind":"create","collection":"players","body":{"id":"p00000000000001","display_name":"Persisted","status":"active"}}]; manifest.operation({"index":0,"kind":"create","collection":"players","record_id":"p00000000000001","status":"succeeded"}); manifest.data["status"]="failed"; manifest.save()
    calls=[]
    class W:
        def get(self,c,i): return {"id":i,"display_name":"Persisted","status":"active"}
        def delete(self,c,i): calls.append((c,i)); return {}
        def update(self,*args): return {}
    with pytest.raises(PublishError): recover_rollback(manifest.path,W(),approved=True)
    assert json.loads(manifest.path.read_text())["status"] == "failed"

def test_ambiguous_create_reconciles_when_server_created_before_timeout():
    state={}
    def transport(method,path,body):
        if method=="POST": state[body["id"]]=dict(body); raise TimeoutError("response lost")
        return {"id":path.rsplit("/",1)[-1],**state[path.rsplit("/",1)[-1]]}
    writer=PocketBaseWriter(AuthSession("t","a"),transport=transport)
    with pytest.raises(TimeoutError): writer.create("players", {"id":"p00000000000001","display_name":"X","status":"active"})
    result=reconcile_create(writer,"players","p00000000000001",{"id":"p00000000000001","display_name":"X","status":"active"})
    assert result["accepted"] is True

def test_cross_process_lock_blocks_second_handle(tmp_path):
    path=tmp_path/"lock"
    with CrossProcessLock(path):
        with pytest.raises(PublishError):
            with CrossProcessLock(path): pass

def test_post_publication_verification():
    payload={"attendance":[{"name":"Aleks","goals":2,"assists":1}],"date":"2026-10-24"}
    records={"appearances":[{"id":"a","matchday":"md","player":"p","goals":2,"assists":1}]}
    result=verify_import(records,payload,{"aleks":"p"},"md")
    assert result["ok"] and result["goals"]==2 and result["assists"]==1
