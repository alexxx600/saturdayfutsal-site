from __future__ import annotations
import hashlib, json, os, sys
from datetime import date
from pathlib import Path
import streamlit as st
from importer_core import approval_requirements, reset_import_state, validate_fixture
from pocketbase_read import health, records
from publisher import PUBLISH_ENABLED, PocketBaseWriter, RecoveryManifest, SequentialPublisher, authenticate, build_operations, incomplete_manifests, plan_digest, reconcile_create, reconcile_manifest, verify_import

def sanitized_error(exc: BaseException) -> str:
    out=[]; cur=exc
    while cur is not None and len(out)<4:
        out.append(f"{type(cur).__name__}: {str(cur).replace(chr(10),' ')[:300]}"); cur=cur.__cause__ or cur.__context__
    return " <- ".join(out)

st.set_page_config(page_title="Saturday Futsal Importer", page_icon="⚽", layout="wide")
st.title("Saturday Futsal · Stats Importer"); st.caption("Local administrator importer · explicit approval required")
with st.sidebar:
    st.header("PocketBase"); st.session_state.setdefault("auth_session", None)
    email=st.text_input("Administrator email"); password=st.text_input("Administrator password", type="password")
    if st.button("Authenticate"):
        try: st.session_state["auth_session"]=authenticate(email,password); st.success("Authenticated in memory")
        except Exception as exc: st.error(f"Authentication failed: {sanitized_error(exc)}")
    if st.session_state.get("auth_session") and st.button("Log out"): st.session_state["auth_session"]=None; st.rerun()
    if st.button("Check connectivity"):
        try: st.success(f"Healthy ({health().get('code','OK')})")
        except Exception as exc: st.error(f"Connection failed: {sanitized_error(exc)}")
    if PUBLISH_ENABLED: st.success("Production publishing enabled · review and confirmation required")
    else: st.info("Publishing gate is disabled. Credentials remain in memory only.")
    pending=incomplete_manifests()
    if pending:
        st.warning(f"{len(pending)} incomplete import(s) require recovery review."); selected=st.selectbox("Recovery manifest",[str(p) for p in pending]); data=json.loads(Path(selected).read_text(encoding="utf-8")); st.json({"import_id":data.get("import_id"),"status":data.get("status"),"operations":data.get("operations",[])})
        ok=st.checkbox("I approve recovery action for this manifest")
        if st.button("Reconcile pending operations",disabled=not(PUBLISH_ENABLED and ok and st.session_state.get("auth_session"))):
            try: st.json(reconcile_manifest(selected,PocketBaseWriter(st.session_state["auth_session"]),approved=True))
            except Exception as exc: st.error(f"Recovery reconciliation failed: {sanitized_error(exc)}")

file=st.file_uploader("Upload statistics JSON",type=["json"]); paste=st.text_area("Or paste JSON",height=180); payload=None
if file:
    try:
        raw=file.getvalue(); reset_import_state(st.session_state,hashlib.sha256(raw).hexdigest()); payload=json.loads(raw.decode("utf-8"))
    except Exception as exc: st.error(f"Invalid JSON: {sanitized_error(exc)}")
elif paste.strip():
    try: reset_import_state(st.session_state,hashlib.sha256(paste.encode()).hexdigest()); payload=json.loads(paste)
    except Exception as exc: st.error(f"Invalid JSON: {sanitized_error(exc)}")

if payload:
    payload["season"]=st.selectbox("Season",[str(payload.get("season",""))]); payload["date"]=st.date_input("Matchday date",value=date.fromisoformat(payload.get("date",date.today().isoformat()))).isoformat(); payload["proposed_gameweek"]=int(st.number_input("Gameweek",min_value=1,step=1,value=int(payload.get("proposed_gameweek",1))))
    if st.checkbox("I confirm the proposed gameweek for a missing matchday"): payload["confirmed_gameweek"]=payload["proposed_gameweek"]
    if st.button("Run dry-run validation",type="primary"):
        try:
            season=next((s for s in records("seasons") if str(s.get("name"))==str(payload["season"])),None); payload["season_id"]=season["id"] if season else payload["season"]; st.session_state["result"]=validate_fixture(payload,records("players"),records("matchdays"),records("appearances",expand="player,matchday"))
        except Exception as exc: st.error(f"Read-only validation failed: {sanitized_error(exc)}")

result=st.session_state.get("result")
if result:
    cols=st.columns(3); cols[0].metric("Attendance",result["totals"]["attendance"]); cols[1].metric("Goals",result["totals"]["goals"]); cols[2].metric("Assists",result["totals"]["assists"])
    for w in result["warnings"]: st.warning(w)
    for e in result["errors"]: st.error(e)
    st.dataframe(result["normalized"],use_container_width=True)
    sid=next((s["id"] for s in records("seasons") if s.get("name")==str(payload.get("season"))),str(payload.get("season"))); ops=build_operations(payload,result,sid); digest=plan_digest(ops); req=approval_requirements(ops)
    st.subheader("Approved operation plan"); st.caption(f"{len(ops)} operations · plan digest `{digest[:16]}`"); st.dataframe([{ "#":i+1,"kind":o["kind"],"collection":o["collection"],"id":o.get("body",{}).get("id",""),"summary":o.get("body",{}).get("display_name",o.get("body",{}).get("player",""))} for i,o in enumerate(ops)],use_container_width=True)
    p_ok=True; r_ok=True; m_ok=True
    if req["player_creations"]: p_ok=st.checkbox(f"Approve creation of: {', '.join(req['player_creations'])}",key="approve_players")
    if req["renames"]: r_ok=st.checkbox(f"Approve rename: {', '.join(f'{a} → {b}' for a,b in req['renames'])}",key="approve_renames")
    if req["matchday_creations"]: m_ok=st.checkbox(f"Approve matchday creation: {', '.join(f'Gameweek {g} ({d[:10]})' for g,d in req['matchday_creations'])}",key="approve_matchday")
    backup=st.checkbox("I confirm a recent database backup exists",key="backup_ok"); final=st.checkbox("I explicitly approve this complete operation plan",key="final_ok")
    if not PUBLISH_ENABLED: st.info("Publishing gate is disabled. Set SATURDAY_FUTSAL_ENABLE_PUBLISH=true for an approved controlled run.")
    if st.button("Publish approved plan",disabled=not PUBLISH_ENABLED or bool(result["errors"])):
        if result["errors"]: st.error("Resolve all validation errors before publishing")
        elif not(p_ok and r_ok and m_ok and backup and final): st.error("All approval confirmations are required")
        elif not st.session_state.get("auth_session"): st.error("Authenticate before publishing")
        else:
            try:
                lp,lm,la=records("players"),records("matchdays"),records("appearances",expand="player,matchday"); refreshed=validate_fixture(payload,lp,lm,la)
                if refreshed["errors"]: raise RuntimeError("Live validation failed: "+"; ".join(refreshed["errors"]))
                rops=build_operations(payload,refreshed,sid)
                if plan_digest(rops)!=digest: raise RuntimeError("Live data changed the approved plan; approval invalidated")
                manifest=RecoveryManifest(); manifest.prepare(rops); writer=PocketBaseWriter(st.session_state["auth_session"]); pub=SequentialPublisher(writer,manifest,lambda o:reconcile_create(writer,o["collection"],o.get("body",{}).get("id",""),o.get("body",{})))
                published=pub.publish(rops,backup_confirmed=backup,explicit_confirmation=final); post={"players":records("players"),"matchdays":records("matchdays"),"appearances":records("appearances",expand="player,matchday")}; ids={x.canonical_name.casefold():(x.player_id or pub.created_by_name.get(x.canonical_name.casefold())) for x in refreshed["matches"]}; md=pub.created_matchday_id or (refreshed.get("existing_matchday") or {}).get("id"); verification=verify_import(post,payload,ids,md)
                if not verification["ok"]: raise RuntimeError(f"Post-publication verification failed: {verification}")
                published["verification"]=verification; st.session_state["published_manifest"]=published; st.success("Publication completed and verified.")
            except Exception as exc: st.error(f"Publication failed: {sanitized_error(exc)}")
    if st.session_state.get("published_manifest"): st.download_button("Download recovery manifest",json.dumps(st.session_state["published_manifest"],indent=2),"recovery-manifest.json","application/json")
    st.download_button("Download validated manifest",json.dumps(result,indent=2,default=str),"validated-import-manifest.json","application/json")
