"""Isolated exact-pair current-source corroboration of retained v45 material.

Reads two independently scoped existing evidence handles and only their
explicitly selected native part/owner rows, in one bounded source snapshot.
Not captured-time relation, producer authority, event membership, source
completeness, persistent proof, source update or a public tool.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import sqlite3

from penpal.sources.recipes.engine import RecipeEngine
from penpal.sources.recipes.native_sql_fixture import _file_stamp
from penpal.sources.recipes.native_sql_observation import Scope, digest, ident, _parse_projection, _projection_query
from penpal.sources.recorded_eligibility import (
    _columns, _descriptor, _observe_source, _selected_registration, _Refused,
)
from penpal.sources.recorded_relation_recorder import MAX_FIELD_BYTES, MAX_RAW_BYTES, _schema
from penpal.sources.verify_evidence import (
    _bucket_permitted, _compare, _connect, _db_stamp, _policy, _resolve_cursor, _retained_selection, Unsupported,
)
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.sources.sink import SourceMaterialConflict
from penpal.utils.paths import db_lock_path, resolve_database_path


def _unknown():
    return {"status":"unknown","relation":None,"observed_at":None,
            "capture_time_declaration":"unknown","event_membership":"unknown",
            "producer_identity":"unknown","producer_generation":"unknown","ordinary_coverage":"unknown"}


def _require(value):
    if not value:
        raise _Refused("unknown","pair_unavailable")


def _selector(value):
    return (type(value) is str and 1<=len(value.encode("utf-8",errors="surrogatepass"))<=4096
            and value.strip()==value and not any(0xD800<=ord(c)<=0xDFFF for c in value))


def _unique(pairs):
    obj={}
    for key,value in pairs:
        _require(key not in obj)
        obj[key]=value
    return obj


def _pk_index(conn,table,key):
    # One exact text primary key index is the packaged SQL capability; no
    # rowid alias or inferred composite/partial key. Conservative future shapes.
    rows=conn.execute("SELECT name,origin,partial FROM pragma_index_list(?) LIMIT 65",(table,)).fetchall()
    _require(len(rows)<=64)
    keys=[r[0] for r in rows if r[1]=="pk" and not r[2]]
    _require(len(keys)==1)
    ident(keys[0])
    info=conn.execute("SELECT name FROM pragma_index_info(?) LIMIT 2",(keys[0],)).fetchall()
    _require(len(info)==1 and info[0][0]==key)
    return keys[0]


def _key_plan(plan,index,key):
    return any("SEARCH" in r[3] and index in r[3] and f"({key}=?" in r[3] for r in plan)


class _Points:
    """Bound exact-key source reads before materializing selected payloads."""
    def __init__(self,conn,scope):
        self.conn=conn
        self.scope=scope
        self.remaining=MAX_RAW_BYTES
        self.indexes={}

    def row(self,table,key,selector,partition_col=None,projection=None,required=()):
        _require(_selector(selector))
        cols=_columns(self.conn,table,key)
        _require(set(required)<=set(cols) and (partition_col is None or partition_col in cols))
        index=_pk_index(self.conn,table,key)
        self.indexes[table]=(index,key)
        where=f" FROM {ident(table)} INDEXED BY {ident(index)} WHERE {ident(key)}=?"
        args=[selector]
        if partition_col is not None:
            where+=f" AND {ident(partition_col)}=?"
            args.append(self.scope.partition)
        where+=" LIMIT 2"
        lengths=",".join(f"length(CAST({ident(c)} AS BLOB))" for c in cols)
        size_query=f"SELECT {lengths}"+where
        _require(_key_plan(self.conn.execute("EXPLAIN QUERY PLAN "+size_query,args),index,key))
        sizes=self.conn.execute(size_query,args).fetchall()
        _require(len(sizes)==1 and all(n is None or n<=MAX_FIELD_BYTES for n in sizes[0]))
        self.remaining-=sum(n or 0 for n in sizes[0])
        _require(self.remaining>=0)
        if projection is None:
            return
        query=projection+where
        _require(_key_plan(self.conn.execute("EXPLAIN QUERY PLAN "+query,args),index,key))
        rows=self.conn.execute(query,args).fetchall()
        _require(len(rows)==1)
        return rows[0]

    def entity(self,entity,selector):
        required={entity.key,entity.partition,entity.revision,*(f.column for f in entity.fields)}
        if entity.text_column:
            required.add(entity.text_column)
        record=self.row(entity.table,entity.key,selector,entity.partition,_projection_query(entity),required)
        parsed=_parse_projection(entity,self.scope,record)
        _require(parsed is not None and parsed[0].key.native_id==selector)
        return parsed[0]

    def ordinary(self,history,native_id):
        # Same packaged ordinary query, explicit point predicates pushed
        # through wrapper. Joined native tables must have qualified PK SEARCH.
        query=f"SELECT * FROM ({history.query.strip().rstrip(';')}) q WHERE q.{ident(history.fields['conversation_id'])}=? AND q.{ident(history.fields['message_id'])}=? LIMIT 2"
        args=(self.scope.partition,native_id)
        plan=self.conn.execute("EXPLAIN QUERY PLAN "+query,args).fetchall()
        _require(all("SEARCH" in r[3] for r in plan) and len(plan)==len(self.indexes)
                 and all(_key_plan(plan,index,key) for index,key in self.indexes.values()))
        rows=self.conn.execute(query,args).fetchall()
        _require(len(rows)==1)
        return dict(rows[0])


def _matches_discriminator(observation,discriminator):
    return discriminator is None or dict(observation.fields).get(discriminator[0])==discriminator[1]


def _read_source_pair(path,schema,partition,native_ids,ordinals):
    manifest,projection,pin,tool,history=schema
    entities={e.name:e for e in manifest.entities}
    _require(len(entities)==len(manifest.entities))
    part=entities[projection["text_entity"]]
    ownership=[r for r in manifest.relations if r.kind==projection["owner_relation"] and r.source==part.name]
    _require(len(ownership)==1 and part.text_column)
    ownership=ownership[0]
    owner=entities[ownership.target]
    # Exactly two entity shape; selected owners are structural-only.
    _require(owner.name!=part.name and owner.text_column is None and len(entities)==2)
    def observe(conn,deadline,before):
        _require(not any(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(t,)).fetchone()
                         for t in projection["exclusive_absent_tables"]))
        scope=Scope(digest(["corroboration-only",str(path),before[0][:2],pin]),manifest.schema_id,partition,"corroboration-only")
        points=_Points(conn,scope)
        root=projection["partition_root"]
        points.row(root["table"],root["key"],partition)
        material=tuple(points.entity(part,key) for key in native_ids)
        _require(all(m.projection_sha256 and _matches_discriminator(m,ownership.source_discriminator) for m in material))
        owner_ids=tuple(dict(m.fields).get(ownership.field) for m in material)
        _require(all(_selector(key) for key in owner_ids))
        owners={key:points.entity(owner,key) for key in dict.fromkeys(owner_ids)}
        _require(all(_matches_discriminator(o,ownership.target_discriminator) for o in owners.values()))
        # Preserve packaged local role/parent consistency on the selected
        # structural owners, without expanding to any third native record.
        for spec in manifest.relations:
            if spec.kind=="native_parent_reference" and spec.source==owner.name:
                _require(all(_matches_discriminator(o,spec.source_discriminator)
                             or dict(o.fields).get(spec.field) is None for o in owners.values()))
        if owner_ids[0]==owner_ids[1]:
            relation="same_observed_owner"
        else:
            relations=[]
            for spec in manifest.relations:
                if spec.kind!="native_parent_reference" or spec.source!=owner.name or spec.target!=owner.name:
                    continue
                for i,other,kind in ((0,1,"declared_parent_owner"),(1,0,"declared_child_owner")):
                    child,parent=owners[owner_ids[i]],owners[owner_ids[other]]
                    if (_matches_discriminator(child,spec.source_discriminator)
                            and _matches_discriminator(parent,spec.target_discriminator)
                            and dict(child.fields).get(spec.field)==parent.key.native_id):
                        relations.append(kind)
            _require(len(relations)==1)
            relation=relations[0]
        events=[]
        for m,owner_id,ordinal in zip(material,owner_ids,ordinals,strict=True):
            native=m.key.native_id
            raw=points.ordinary(history,native)
            event,recognized,failed,content=RecipeEngine()._evaluate_record(
                tool,history,raw,path.name,path.parent,path,ordinal)
            _require(event is not None and recognized and not failed and content)
            ref=event.native_partition_ref
            _require(ref is not None and ref.manifest==pin and ref.partition==partition
                     and ref.native_id==native and ref.material_locator==str(path.parent)
                     and ref.evidence_locator==str(path)
                     and event.actor==dict(owners[owner_id].fields).get(projection["role_field"])
                     and hashlib.sha256(event.intent.encode()).hexdigest()==m.projection_sha256)
            events.append(event)
        return relation,tuple(events)
    return _observe_source(path,observe)


def _scoped_pair(conn,cfg,home,evidence_ids,instance_id,token,client,schema,partition,native_ids):
    # Authorize both endpoints separately before opening any source page.
    retained=tuple(_retained_selection(conn,token,client,eid) for eid in evidence_ids)
    _require(all(r is not None and _bucket_permitted(conn,cfg,r) for r in retained))
    # Only after both current grants/retained rows qualify may the exact
    # cursor registration be selected. Neither lookup touches the source.
    selected=tuple((*r[:4],_resolve_cursor(conn,home,r,instance_id),r[5]) for r in retained)
    first,second=selected
    _require(first[0]==second[0] and first[3]==second[3] and first[4]==second[4]
             and first[1]["event_id"]!=second[1]["event_id"])
    registration=_selected_registration(conn,first[3]["id"],instance_id)
    path=_descriptor(home,registration,schema)
    tool=schema[3]
    for native,selection in zip(native_ids,selected,strict=True):
        _,row,stored,source,_,_=selection
        meta=json.loads(stored["metadata_json"],object_pairs_hook=_unique)
        # Exact stored parser identity constrains selector BEFORE source read.
        # Concatenated external_id alone can be ambiguous for colon IDs.
        _require(type(meta) is dict and meta.get("tool")==tool.id
                 and meta.get("conversation_id")==partition
                 and stored["external_id"]==f"{partition}:{native}"
                 and row["locator"]==str(path) and source["locator"]==str(path.parent)
                 and type(row["line"]) is int and 1<=row["line"]<=2**31-1)
    return selected,registration,path


def corroborate_pair(home,evidence_ids,instance_id,schema_id,partition,native_ids,token,client):
    """Private isolated pair API. Inputs are explicit selectors, not proof."""
    result=_unknown()
    if (os.environ.get("PENPAL_ISOLATED")!="1" or not isinstance(home,Path)
            or home!=Path.home().resolve() or type(instance_id) is not int or not 1<=instance_id<=2**63-1
            or type(evidence_ids) is not tuple or len(evidence_ids)!=2
            or not all(type(i) is int and 1<=i<=2**63-1 for i in evidence_ids) or len(set(evidence_ids))!=2
            or type(native_ids) is not tuple or len(native_ids)!=2
            or not all(_selector(k) for k in native_ids) or len(set(native_ids))!=2 or not _selector(partition)):
        return result
    try:
        if home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()):
            return result
        cfg,cleaning,policy=_policy(home)
        db=resolve_database_path(Path(cfg.app.db_path).expanduser()).resolve()
        stamp=_db_stamp(db);lock=db_lock_path(db)
        if lock.is_symlink() or not lock.is_file():
            return result
        with lock.open("rb") as guard:
            fcntl.flock(guard,fcntl.LOCK_SH|fcntl.LOCK_NB)
            schema=_schema(schema_id)
            with closing(_connect(db)) as conn:
                selected,registration,path=_scoped_pair(conn,cfg,home,evidence_ids,instance_id,token,client,schema,partition,native_ids)
                ordinals=tuple(s[1]["line"] for s in selected)
                (relation,events),source_stamp=_read_source_pair(path,schema,partition,native_ids,ordinals)
                _require(all(_compare(conn,cfg,cleaning,s,e) for s,e in zip(selected,events,strict=True)))
            observed=datetime.now(timezone.utc).isoformat()
            with closing(_connect(db)) as conn:
                fresh=_scoped_pair(conn,cfg,home,evidence_ids,instance_id,token,client,schema,partition,native_ids)
                _require(fresh==(selected,registration,path))
                _require(all(_compare(conn,cfg,cleaning,s,e) for s,e in zip(selected,events,strict=True)))
            fresh_cfg,_,fresh_policy=_policy(home)
            _require(fresh_policy==policy and _db_stamp(db)==stamp
                     and resolve_database_path(Path(fresh_cfg.app.db_path).expanduser()).resolve()==db
                     and _descriptor(home,registration,schema)==path
                     and path.resolve()==path and _file_stamp(path)==source_stamp)
            return {**result,"status":"corroborated_as_of","relation":relation,"observed_at":observed}
    except (_Refused,Unsupported,RecordingRefused,SourceMaterialConflict,OSError,sqlite3.Error,
            ValueError,RuntimeError,TypeError,KeyError,AttributeError,OverflowError,RecursionError):
        return result
