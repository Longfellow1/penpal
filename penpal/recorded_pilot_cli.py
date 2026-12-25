"""Owner-only selected preview profile, staged acceptance (not default CLI).

Bootstrap before Penpal path/config/import side effects.  Each invocation
reopens the explicit owner profile; never discovers or clones an existing
Penpal account, starts a daemon, or rewrites a host configuration.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import pwd
import stat
import sqlite3
import sys
from contextlib import contextmanager
from uuid import uuid4


def _root(value):
    root=Path(value)
    real=Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    if (root.resolve()!=root or not root.is_dir() or root.is_relative_to(real)
            or real.is_relative_to(root) or root.stat().st_uid!=os.getuid()
            or root.stat().st_mode & 0o077 or (root/".penpal").is_symlink()):
        raise ValueError("explicit isolated owner profile required")
    return root


def _read_json(path):
    info=path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid()
            or info.st_mode & 0o077 or path.resolve()!=path or info.st_size>4096):
        raise ValueError("selected pilot permit unavailable")
    return json.loads(path.read_text())


def _read_permit(root):
    data=_read_json(root/".penpal"/"selected-preview.json")
    if set(data)!={"version","enrollment","client"} or data["version"]!=1:
        raise ValueError("selected pilot permit unavailable")
    return data


def _write_json(path,permit):
    with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"w") as handle:
        json.dump(permit,handle)
        handle.flush();os.fsync(handle.fileno())


def _pending(root):
    return root/".penpal"/"selected-preview-pending.json"


def _write_permit(root,permit):
    _write_json(root/".penpal"/"selected-preview.json",permit)


def _db(root):
    path=root/".penpal"/"penpal.db"
    if path.resolve()!=path:
        raise ValueError("selected pilot store unavailable")
    return path


@contextmanager
def _opened(root):
    from penpal.store.recorded_stage import ManagedLineage,prepared_scope
    from penpal.store.db import init_db,close
    from penpal.sources.recorded_relation_recorder import Recorder
    permit=_read_permit(root)
    db=_db(root)
    if not db.is_file():
        raise ValueError("selected pilot store unavailable")
    lineage=ManagedLineage(root/".penpal"/"selected-preview-epoch")
    with prepared_scope(db,lineage):
        init_db(db)
        from penpal.store.db import get_conn
        _reviewed_permit(get_conn(),permit)
        try:
            yield permit,lineage,Recorder(lineage)
        finally:
            close()


def _reviewed_permit(conn,permit):
    row=conn.execute("SELECT value FROM app_state WHERE key='selected_preview_authority'").fetchone()
    data=json.loads(row[0]) if row else {}
    if (data.get("enrollment")!=permit["enrollment"] or data.get("client")!=permit["client"]
            or not isinstance(data.get("plan"),str)):
        raise ValueError("selected pilot permit mismatch")
    return data


def _gate(root,permit,conn,client):
    # The permit alone is not grant authority. Existing ordinary MCP read
    # gate still independently authenticates current token+client+scope.
    if client!=permit["client"] or _read_permit(root)!=permit:
        return False
    _reviewed_permit(conn,permit)
    row=conn.execute("SELECT active,mode,route_generation FROM recorded_owner WHERE enrollment=?",
                     (permit["enrollment"],)).fetchone()
    return bool(row and tuple(row)==(1,"observing",0))


def _json(value):
    print(json.dumps(value,ensure_ascii=False),flush=True)


def _status(root):
    import sqlite3
    from contextlib import closing
    from penpal.store.recorded_stage import ManagedLineage,prepared_scope,require_private_connection
    path=root/".penpal"/"selected-preview.json"
    if not path.exists():
        return {"status":"setup_incomplete" if (root/".penpal").exists() else "off","coverage":"unknown"}
    permit=_read_permit(root)
    db=_db(root)
    lineage=ManagedLineage(root/".penpal"/"selected-preview-epoch")
    with prepared_scope(db,lineage), closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=.1)) as conn:
        conn.execute("PRAGMA query_only=ON")
        require_private_connection(conn,lineage)
        _reviewed_permit(conn,permit)
        row=conn.execute("SELECT active,mode,route_generation FROM recorded_owner WHERE enrollment=?",
                         (permit["enrollment"],)).fetchone()
        state="active" if row and tuple(row)==(1,"observing",0) else "off"
        return {"status":state,"coverage":"unknown","profile":"selected_only","default_store":"unchanged"}


def _dispatch(root,args):
    if args.command in ("status","inspect"):
        from penpal.utils.paths import read_only_data_dir_resolution
        with read_only_data_dir_resolution():
            if args.command=="status":
                _json(_status(root));return
            from penpal.sources.recorded_pilot import inspect
            from penpal.mcp.auth import valid_client_id
            if not valid_client_id(args.client):
                raise ValueError("explicit narrow client required")
            result=inspect(root,args.source,args.schema,args.partition)
            from penpal.store.native_relations import digest
            result["confirm"]=digest([result.pop("plan"),args.client])
            result["scope"]="selected only; no existing Penpal history copied"
            _json(result);return
    if args.command=="enable":
        # Only a newly created profile or its exact pending owner setup can
        # resume. Existing default data/config/grants are never adopted.
        base=root/".penpal"
        pending_path=_pending(root)
        prior=_read_json(pending_path) if pending_path.is_file() else None
        if os.path.lexists(base) and prior is None:
            raise ValueError("fresh selected profile required")
        if any((base/name).exists() for name in (".env","config.toml","cleaning.toml","selected-preview.json")):
            raise ValueError("fresh selected profile required")
        from penpal.utils.paths import read_only_data_dir_resolution
        with read_only_data_dir_resolution():
            from penpal.sources.recorded_pilot import inspect,seed,verify_seed
            from penpal.mcp.auth import valid_client_id
            from penpal.store.native_relations import digest
            if not valid_client_id(args.client):
                raise ValueError("explicit narrow client required")
            plan=inspect(root,args.source,args.schema,args.partition)["plan"]
            if args.confirm!=digest([plan,args.client]):
                raise ValueError("stale pilot confirmation")
        if prior is None:
            base.mkdir(mode=0o700)
            prior={"version":1,"enrollment":uuid4().hex,"client":args.client,
                   "selection":digest([args.source,args.schema,args.partition]),"plan":plan}
            _write_json(pending_path,prior)
        else:
            if (set(prior)!={"version","enrollment","client","selection","plan"} or prior["version"]!=1
                    or prior["client"]!=args.client
                    or prior["selection"]!=digest([args.source,args.schema,args.partition])):
                raise ValueError("pending selected setup mismatch")
            # Recovery is only for the exact previously reviewed source plan.
        from penpal.store.db import init_db,close,read_schema_version,get_conn
        from penpal.store.repository import set_state
        from penpal.store.recorded_stage import ManagedLineage,prepare,prepared_scope
        from penpal.sources.recorded_relation_recorder import Recorder
        db=_db(root)
        epoch_path=base/"selected-preview-epoch"
        if read_schema_version(db)==46:
            lineage=ManagedLineage(epoch_path)
        else:
            init_db(db)
            conn=get_conn()
            if any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                   for table in ("raw_events","sources","access_grants")):
                raise ValueError("pending profile contains canonical data")
            set_state("status","running");set_state("sources_onboarded",'{"via":"selected-pilot"}')
            lineage=ManagedLineage(epoch_path,create=not epoch_path.exists())
            prepare(lineage)
        with prepared_scope(db,lineage):
            init_db(db)
            conn=get_conn()
            existing=conn.execute("SELECT active,mode,head FROM recorded_owner WHERE enrollment=?",
                                  (prior["enrollment"],)).fetchone()
            if existing:
                # Verify every retained baseline anchor, source/cursor/policy
                # and owner receipt before finalizing an interrupted permit.
                if tuple(existing)!=(1,"observing",0) or plan!=prior["plan"]:
                    raise ValueError("pending committed baseline unavailable")
                enrollment=prior["enrollment"]
                count=verify_seed(Recorder(lineage),enrollment,prior["client"],prior["plan"])
                _reviewed_permit(conn,{"enrollment":enrollment,"client":prior["client"]})
            else:
                # Exact pending profile and no prior canonical ambiguity;
                # seed verifies emptiness in the owning transaction.
                if prior["plan"]!=plan:
                    raise ValueError("pending source changed; new isolated profile required")
                enrollment,count=seed(Recorder(lineage),root,args.source,args.schema,args.partition,plan,
                                      enrollment=prior["enrollment"],client=prior["client"])
            _write_permit(root,{"version":1,"enrollment":enrollment,"client":args.client})
            pending_path.unlink()
            close()
        _json({"status":"active","baseline_anchors":count,"coverage":"unknown","profile":"selected_only"})
        return
    with _opened(root) as (permit,lineage,rec):
        from penpal.store.db import get_conn
        from penpal.mcp.auth import create_grant,check_access,revoke_grants,TOKEN_ENV,CLIENT_ENV
        if args.command=="grant":
            with lineage.locked():
                if (args.confirm!=permit["client"] or not _gate(root,permit,get_conn(),permit["client"])):
                    raise ValueError("explicit active client confirmation required")
                if get_conn().execute("SELECT 1 FROM access_grants WHERE client_id=? AND revoked_at IS NULL LIMIT 1",(permit["client"],)).fetchone():
                    raise ValueError("pilot client already granted")
                token=create_grant(permit["client"],buckets=["Work"],sources=["ai_tools"],operations=["read"],
                                   purpose="selected preview pilot")
            # Same one-time credential behavior as ordinary local grant CLI.
            _json({"client":permit["client"],"token":token,"scope":"Work/ai_tools/read",
                   "notice":"Returned content may be sent to the client's cloud model."})
        elif args.command=="revoke":
            with lineage.locked():
                _reviewed_permit(get_conn(),permit)
                if args.confirm!=permit["client"] or _read_permit(root)!=permit:
                    raise ValueError("client confirmation mismatch")
                _json({"revoked":revoke_grants(permit["client"])})
        elif args.command=="capture":
            from penpal.sources.recorded_pilot import capture
            if not _gate(root,permit,get_conn(),permit["client"]):
                raise ValueError("selected pilot off")
            _json(capture(rec,permit["enrollment"]))
        elif args.command=="disable":
            from penpal.sources.recorded_control import preview_release,commit_release
            plan=preview_release(rec,permit["enrollment"])
            if args.confirm is None:
                _json({"status":"active","confirm":plan.confirmation,"coverage":"unknown"});return
            if args.confirm!=plan.confirmation:
                raise ValueError("stale disable confirmation")
            commit_release(rec,plan)
            _json({"status":"off","canonical":"preserved","coverage":"unknown"})
        elif args.command=="serve":
            import asyncio
            from penpal.mcp.server import build_server
            from penpal.mcp.transport import serve_stdio
            from penpal.config import Config
            client=os.environ.get(CLIENT_ENV)
            token=os.environ.get(TOKEN_ENV)
            grant=check_access(token,client,"read").grant
            if (client!=permit["client"] or grant is None or grant.buckets!=("Work",)
                    or grant.sources!=("ai_tools",) or grant.operations!=("read",)):
                raise ValueError("selected pilot grant unavailable")
            active=_gate(root,permit,get_conn(),client)
            kw={}
            if active:
                kw=dict(experimental_event_preview=True,recorded_lineage=lineage,
                        recorded_gate=lambda conn,client:_gate(root,permit,conn,client))
            server=build_server(token_provider=lambda:token,client_provider=lambda:client,**kw)
            allowed={"search_context","get_evidence","get_timeline","get_event_evidence_preview"}
            for tool in asyncio.run(server.list_tools()):
                if tool.name not in allowed:
                    server.remove_tool(tool.name)
            cfg=Config.load(rewrite_legacy=False)
            if cfg.db_path_expanded!=_db(root):
                raise ValueError("selected pilot store mismatch")
            serve_stdio(server,config=cfg)


def main():
    parser=argparse.ArgumentParser(description="Explicit isolated selected evidence preview pilot")
    parser.add_argument("--profile",required=True)
    commands=parser.add_subparsers(dest="command",required=True)
    commands.add_parser("status")
    for name in ("inspect","enable"):
        command=commands.add_parser(name)
        command.add_argument("--source",required=True)
        command.add_argument("--schema",required=True)
        command.add_argument("--partition",required=True)
        command.add_argument("--client",required=True)
        if name=="enable":command.add_argument("--confirm",required=True)
    commands.add_parser("capture")
    for name in ("grant","revoke","disable"):
        command=commands.add_parser(name)
        command.add_argument("--confirm",required=name!="disable")
    commands.add_parser("serve")
    args=parser.parse_args()
    try:
        root=_root(args.profile)
        os.environ["HOME"]=str(root)
        os.environ["PENPAL_ISOLATED"]="1"
        os.environ.pop("PENPAL_DEV",None)
        _dispatch(root,args)
    except (ValueError,OSError,RuntimeError,KeyError,TypeError,sqlite3.Error) as exc:
        # Never echo source path/data/credential in an error.
        print(json.dumps({"status":"incomplete","reason":type(exc).__name__}),file=sys.stderr)
        return 1
    return 0


if __name__=="__main__":
    raise SystemExit(main())
