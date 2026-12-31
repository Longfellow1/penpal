"""Dormant generic SQL entity observation model. Fixture acquisition only.

The caller owns a trusted, query-only SQLite connection, verified package
manifest, underlying DB instance, source partition, and capture authority.
The model proves only one bounded read snapshot, not current file identity,
freshness, host authorization, producer version, or durable receipt validity.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from time import monotonic
from dataclasses import dataclass, asdict


_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_STRUCTURAL = {"role", "parentID", "parent_id", "type", "synthetic", "ignored",
               "status", "state", "thread_id", "turn_id"}
_MAX_ROWS = 1024
_MAX_TEXT = 81920


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def ident(value: str) -> str:
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError("literal SQL identifier required")
    return '"' + value + '"'


@dataclass(frozen=True)
class Column:
    name: str
    column: str
    json_key: str | None = None
    required_text: bool = False
    allowed_values: tuple[str, ...] = ()


@dataclass(frozen=True)
class Entity:
    name: str
    table: str
    key: str
    partition: str
    revision: str
    fields: tuple[Column, ...]
    # Existing material projection only. No tool payload/argument/result fields.
    text_column: str | None = None
    text_discriminator: tuple[str, str] | None = None
    text_exclude_nonnull: tuple[str, ...] = ()
    partition_index: str = ""


@dataclass(frozen=True)
class Relation:
    source: str
    field: str
    target: str
    kind: str
    source_discriminator: tuple[str, str] | None = None
    target_discriminator: tuple[str, str] | None = None


@dataclass(frozen=True)
class Manifest:
    schema_id: str
    producer_pin: str
    entities: tuple[Entity, ...]
    relations: tuple[Relation, ...]


@dataclass(frozen=True)
class Scope:
    # Host-attested DB instance, NOT directory, inode alone, or canonical source_id.
    instance: str
    schema_id: str
    partition: str
    generation: str


@dataclass(frozen=True, order=True)
class Key:
    scope: Scope
    entity: str
    native_id: str


@dataclass(frozen=True)
class Observation:
    key: Key
    fields: tuple[tuple[str, str | int | None], ...]
    version_digest: str
    projection_sha256: str | None


@dataclass(frozen=True)
class Edge:
    child: Key
    parent: Key
    relation_type: str


@dataclass(frozen=True)
class Snapshot:
    scope: Scope
    manifest_digest: str
    rows: tuple[Observation, ...]
    edges: tuple[Edge, ...]


@dataclass(frozen=True)
class Binding:
    observation: Key
    observation_revision: str
    material_source_id: int
    evidence_id: int
    material_digest: str


@dataclass(frozen=True)
class Delta:
    state: str
    added: tuple[Key, ...] = ()
    changed: tuple[Key, ...] = ()
    removed: tuple[Key, ...] = ()
    invalidate_partition: bool = True


def _bounded(value):
    return type(value) is str and 0 < len(value) <= 4096


def _expr(field: Column) -> str:
    q = ident(field.column)
    if field.json_key is None:
        return q
    if field.json_key not in _STRUCTURAL:
        raise ValueError("unsupported structural JSON field")
    # Reject duplicate relevant key even when SQLite json_extract would take first.
    path = "$." + field.json_key
    return f"CASE WHEN json_valid({q}) AND json_type({q})='object' AND (SELECT count(*) FROM json_each({q}) WHERE key='{field.json_key}') <= 1 THEN json_extract({q},'{path}') ELSE 'INVALID_STRUCTURAL_FIELD' END"


def _projection_query(entity: Entity) -> str:
    """Shared bounded field projection; caller chooses qualified WHERE/limit."""
    aliases={f.name for f in entity.fields}
    if len(aliases)!=len(entity.fields) or len(aliases)>8:
        raise ValueError("invalid structural fields")
    fields=[f"CASE WHEN length(CAST({_expr(f)} AS BLOB))>4096 THEN 'INVALID_STRUCTURAL_FIELD' ELSE {_expr(f)} END AS {ident(f.name)}" for f in entity.fields]
    projection=""
    if entity.text_column:
        if not entity.text_discriminator or entity.text_discriminator[0] not in aliases:
            raise ValueError("invalid text discriminator")
        typ,literal=entity.text_discriminator
        if literal!="text":
            raise ValueError("invalid text discriminator")
        q=ident(entity.text_column)
        predicate=f"{_expr(next(f for f in entity.fields if f.name==typ))}='text'"
        for name in entity.text_exclude_nonnull:
            if name not in aliases:
                raise ValueError("invalid exclusion field")
            predicate+=f" AND {_expr(next(f for f in entity.fields if f.name==name))} IS NULL"
        text=f"json_extract({q},'$.text')"
        predicate+=f" AND json_type({q},'$.text')='text'"
        projection=f",CASE WHEN {predicate} AND (SELECT count(*) FROM json_each({q}) WHERE key='text')=1 AND length(CAST({text} AS BLOB))<={_MAX_TEXT} THEN {text} WHEN {predicate} THEN 'INVALID_STRUCTURAL_FIELD' END"
    return f"SELECT {ident(entity.key)},{ident(entity.revision)}"+(","+",".join(fields) if fields else "")+projection


def _parse_projection(entity: Entity, scope: Scope, record):
    key,revision=record[:2]
    values=tuple(zip((f.name for f in entity.fields),record[2:2+len(entity.fields)]))
    if (not _bounded(key) or type(revision) is not int
            or any(v=="INVALID_STRUCTURAL_FIELD" or type(v) not in (str,int,type(None))
                   or (isinstance(v,str) and len(v)>4096) for _,v in values)):
        return None
    mapped=dict(values)
    if any((f.required_text and not _bounded(mapped[f.name]))
           or (f.allowed_values and mapped[f.name] not in f.allowed_values)
           for f in entity.fields):
        return None
    text=record[-1] if entity.text_column else None
    if text=="INVALID_STRUCTURAL_FIELD":
        return None
    encoded=text.encode() if type(text) is str else None
    psha=hashlib.sha256(encoded).hexdigest() if encoded is not None else None
    identity=Key(scope,entity.name,key)
    return Observation(identity,values,digest([revision,values,psha]),psha),len(encoded) if encoded is not None else 0


def _scan(conn: sqlite3.Connection, manifest: Manifest, scope: Scope,
         *, max_rows: int = _MAX_ROWS, raise_sqlite_errors: bool = False) -> Snapshot | None:
    """A complete scoped snapshot or unknown. Never a time-watermark delta."""
    if (not conn.in_transaction or conn.execute("PRAGMA query_only").fetchone()[0] != 1
            or type(max_rows) is not int or not 1 <= max_rows <= _MAX_ROWS or scope.schema_id != manifest.schema_id
            or not all(_bounded(x) for x in (scope.instance, scope.schema_id, scope.partition, scope.generation))
            or not 1 <= len(manifest.entities) <= 4 or len(manifest.relations) > 4):
        return None
    rows: dict[tuple[str, str], Observation] = {}
    projected_bytes = 0
    try:
        if len({e.name for e in manifest.entities}) != len(manifest.entities):
            return None
        for e in manifest.entities:
            ident(e.name)
            aliases = {f.name for f in e.fields}
            if len(aliases) != len(e.fields) or len(aliases) > 8:
                return None
            schema=conn.execute(f"PRAGMA table_info({ident(e.table)})").fetchall()
            table=conn.execute("SELECT type FROM sqlite_master WHERE name=?",(e.table,)).fetchone()
            cols={r[1]:r for r in schema}
            required={e.key,e.partition,e.revision,*(f.column for f in e.fields)}
            if e.text_column:
                required.add(e.text_column)
            if (table is None or table[0]!="table" or not required<=set(cols)
                    or [r[1] for r in schema if r[5]]!=[e.key]):
                return None
            index_cols=conn.execute(f"PRAGMA index_info({ident(e.partition_index)})").fetchall()
            if not index_cols or index_cols[0][2]!=e.partition:
                return None
            query=_projection_query(e)+f" FROM {ident(e.table)} INDEXED BY {ident(e.partition_index)} WHERE {ident(e.partition)}=? ORDER BY {ident(e.key)} LIMIT ?"
            params=(scope.partition,max_rows-len(rows)+1)
            plan=conn.execute("EXPLAIN QUERY PLAN "+query,params).fetchall()
            if not any("SEARCH" in r[3] and e.partition_index in r[3] for r in plan):
                return None
            for record in conn.execute(query,params):
                if len(rows)>=max_rows:
                    return None
                parsed=_parse_projection(e,scope,record)
                if parsed is None:
                    return None
                observation,size=parsed
                projected_bytes+=size
                if projected_bytes>2_097_152:
                    return None
                key=observation.key.native_id
                if (e.name,key) in rows:
                    return None
                rows[(e.name,key)]=observation
        edges=[]
        for relation in manifest.relations:
            if relation.kind not in {"native_parent_reference","native_part_ownership"}:
                return None
            for (kind,_),row in rows.items():
                if kind!=relation.source:
                    continue
                fields=dict(row.fields)
                if relation.source_discriminator and fields.get(relation.source_discriminator[0])!=relation.source_discriminator[1]:
                    if relation.kind=="native_parent_reference" and fields.get(relation.field) is not None:
                        return None
                    continue
                native=fields.get(relation.field)
                parent=rows.get((relation.target,native))
                if parent is None or parent.key==row.key:
                    return None
                if relation.target_discriminator and dict(parent.fields).get(relation.target_discriminator[0])!=relation.target_discriminator[1]:
                    return None
                edges.append(Edge(row.key,parent.key,relation.kind))
        result=Snapshot(scope,digest(asdict(manifest)),tuple(rows.values()),tuple(edges))
        return result if valid_snapshot(result,manifest) else None
    except sqlite3.Error:
        if raise_sqlite_errors:
            raise
        return None
    except (ValueError,StopIteration,TypeError):
        return None


def valid_snapshot(snapshot: Snapshot, manifest: Manifest) -> bool:
    if type(snapshot) is not Snapshot or type(snapshot.scope) is not Scope:
        return False
    if snapshot.manifest_digest!=digest(asdict(manifest)) or snapshot.scope.schema_id!=manifest.schema_id:
        return False
    entities={e.name:e for e in manifest.entities}
    by_key={r.key:r for r in snapshot.rows}
    for row in snapshot.rows:
        spec=entities.get(row.key.entity)
        if spec is None or set(dict(row.fields))!={f.name for f in spec.fields} or len(row.fields)!=len(spec.fields):
            return False
        if row.projection_sha256 is not None and spec.text_column is None:
            return False
    keys=set(by_key)
    if len(keys)!=len(snapshot.rows) or any(k.scope!=snapshot.scope for k in keys):
        return False
    edges={(e.child,e.parent,e.relation_type) for e in snapshot.edges}
    if len(edges)!=len(snapshot.edges) or any(
        e.child not in keys or e.parent not in keys or e.child==e.parent
        or e.relation_type not in {"native_parent_reference","native_part_ownership"}
        for e in snapshot.edges):
        return False
    expected=set()
    for rel in manifest.relations:
        for row in snapshot.rows:
            if row.key.entity!=rel.source:
                continue
            fields=dict(row.fields)
            if rel.source_discriminator and fields.get(rel.source_discriminator[0])!=rel.source_discriminator[1]:
                if rel.kind=="native_parent_reference" and fields.get(rel.field) is not None:
                    return False
                continue
            native=fields.get(rel.field)
            if not _bounded(native):
                return False
            parent=Key(snapshot.scope,rel.target,native)
            if parent not in by_key or (rel.target_discriminator and dict(by_key[parent].fields).get(rel.target_discriminator[0])!=rel.target_discriminator[1]):
                return False
            expected.add((row.key,parent,rel.kind))
    if expected!=edges:
        return False
    # Kahn's algorithm, no recursive stack or inferred edges.
    adjacency={k:[] for k in keys};indegree={k:0 for k in keys}
    for child,parent,_ in edges:
        adjacency[child].append(parent);indegree[parent]+=1
    queue=[k for k in keys if indegree[k]==0];seen=0
    while queue:
        k=queue.pop();seen+=1
        for p in adjacency[k]:
            indegree[p]-=1
            if indegree[p]==0:queue.append(p)
    return seen==len(keys)


def scan(conn: sqlite3.Connection, manifest: Manifest, scope: Scope, *,
         max_rows: int = _MAX_ROWS, vm_ops: int = 200000, seconds: float = 0.5,
         raise_sqlite_errors: bool = False) -> Snapshot | None:
    """Exclusive dedicated query-only connection; no other progress handler.
    The host owns the read transaction. SQLite VM/deadline failure is unknown.
    """
    if type(vm_ops) is not int or vm_ops<=0 or seconds<=0:
        return None
    remaining=vm_ops;deadline=monotonic()+seconds
    chunk=min(1000,vm_ops)
    def progress():
        nonlocal remaining
        remaining-=chunk
        return int(remaining<=0 or monotonic()>=deadline)
    conn.set_progress_handler(progress,chunk)
    try:
        result=_scan(conn,manifest,scope,max_rows=max_rows,raise_sqlite_errors=raise_sqlite_errors)
        if monotonic()>=deadline:
            if raise_sqlite_errors:
                raise TimeoutError("source observation deadline")
            return None
        return result
    except sqlite3.Error:
        if raise_sqlite_errors:
            raise
        return None
    finally:
        conn.set_progress_handler(None,0)


def reconcile(previous: Snapshot, current: Snapshot | None, manifest: Manifest) -> Delta:
    """Any unknown or identity change invalidates; never report removals from unknown."""
    if not valid_snapshot(previous,manifest) or current is None or not valid_snapshot(current,manifest) or current.scope!=previous.scope or current.manifest_digest!=previous.manifest_digest:
        return Delta("unknown")
    old={r.key:r.version_digest for r in previous.rows};new={r.key:r.version_digest for r in current.rows}
    added=tuple(k for k in new if k not in old)
    removed=tuple(k for k in old if k not in new)
    changed=tuple(k for k in new if k in old and old[k]!=new[k])
    # Narrow v44 mechanism: invalidate entire bounded projection before any rebind.
    return Delta("complete",added,changed,removed,bool(added or changed or removed or previous.edges!=current.edges))
