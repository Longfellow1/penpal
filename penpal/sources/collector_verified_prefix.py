"""Isolated fixture prefix verification; no runtime route or persistent receipts."""
from __future__ import annotations
import dataclasses
import hashlib
import json
from datetime import datetime, timezone, timedelta
from copy import deepcopy
from penpal.capture.capture_control import source_writes_allowed
from penpal.config import Config
from penpal.sources import registry, sink
from penpal.sources.cleaning.config import load_cleaning_config
from penpal.sources.cleaning.dedup import _dedup_key, _should_not_dedup
from penpal.sources.collector_checkpoint import cursor_stamp
from penpal.sources.collector_input_boundary import FiniteOwner, stamp
from penpal.sources.collector_observation import ObservationRefused
from penpal.sources.recipes.catalog import load_combined_catalog
from penpal.store.db import get_conn
from penpal.store import buckets


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str,separators=(",",":")).encode()).hexdigest()


class VerifiedPrefixOwner(FiniteOwner):
    """Narrow finite source fixture: unsupported parser dispositions are refused."""
    def __init__(self,source,*,fixture_home,expected=None):
        super().__init__(source,fixture_home=fixture_home)
        self.catalog_dir=source._catalog_dir
        self.dispositions={}
        self.accepted={}
        self.survivors={}
        self.committed={}
        self.raw_lines={}
        self.dedup_complete=False
        files=[p for paths in self.rosters.values() for p in paths]
        if len(files)!=len(set(files)) or sum(obj.raw.count(b"\n") for obj in self.opened.values())>128:
            raise ObservationRefused("unsupported lane roster/record cap")
        self.input_seal=self.seal(get_conn())
        if expected is not None and expected!=self.input_seal:
            raise ObservationRefused("fixture restart input/policy/mapping mismatch")

    def seal(self,conn):
        config=Config.load(rewrite_legacy=False)
        current={t.id:t for t in load_combined_catalog(self.catalog_dir)}
        selected=[]
        for slot,tool,h,_root in self._plans.values():
            t=current.get(slot.tool_id)
            if t is None or dataclasses.asdict(t)!=dataclasses.asdict(tool) or t.history[slot.history_index]!=h:
                raise ObservationRefused("mapping changed")
            selected.append((slot.locator,dataclasses.asdict(tool)))
        rows=[tuple(r) for r in conn.execute("SELECT * FROM policies ORDER BY id LIMIT 33")]
        if len(rows)>32:
            raise ObservationRefused("policy fixture cap")
        state=dict(conn.execute("SELECT key,value FROM app_state WHERE key IN ('status','disabled_sources')"))
        if state.get("disabled_sources"):
            disabled=json.loads(state["disabled_sources"])
            if not isinstance(disabled,list) or not all(isinstance(x,str) for x in disabled):
                raise ObservationRefused("malformed policy")
        if not source_writes_allowed(self.name,conn=conn):
            raise ObservationRefused("source write disabled")
        return digest([selected,config.model_dump(mode="json"),dataclasses.asdict(load_cleaning_config()),rows,state,
                       [(str(p),stamp(obj.st),hashlib.sha256(obj.raw).hexdigest()) for p,obj in sorted(self.opened.items())]])

    def read(self,instance,since,until):
        seen=[]
        for event in super().read(instance,since,until):
            if event.raw_ref in self.raw_lines:
                raise ObservationRefused("duplicate observation ref")
            seen.append(event.raw_ref)
            path=next((p for p in self.rosters[instance.locator] if str(p)==event.evidence_locator),None)
            if path is None:
                raise ObservationRefused("observation outside roster")
            lines=[line+b"\n" for line in self.opened[path].raw.split(b"\n")[:-1]]
            if not isinstance(event.evidence_line,int) or not 1<=event.evidence_line<=len(lines):
                raise ObservationRefused("observation outside line range")
            self.raw_lines[event.raw_ref]=hashlib.sha256(lines[event.evidence_line-1]).hexdigest()
            yield event
        cp=self.checkpoints[instance.locator]
        if cp.proposed is None or cp.read_error:
            raise ObservationRefused("unverified parser proposal")
        expected=[]
        root=self._plans[instance.locator][3]
        for p in self.rosters[instance.locator]:
            rel=p.relative_to(root).as_posix() if p!=root else p.name
            prior=cp.initial.get("files",{}).get(rel,{})
            proposed=cp.proposed["files"].get(rel,{})
            obj=self.opened[p]
            offset=int(prior.get("offset",0))
            first=int(prior.get("line",0))
            if obj.st.st_ino!=prior.get("inode") or obj.st.st_size<offset:
                first=0
            count=obj.raw.count(b"\n")
            if proposed.get("line")!=count or proposed.get("offset")!=len(obj.raw):
                raise ObservationRefused("incomplete proposed raw prefix")
            expected.extend(f"{cp.slot.tool_id}:{rel}:{i}" for i in range(first+1,count+1))
        if seen!=expected:
            raise ObservationRefused("unsupported raw disposition")

    def observe_accept(self,source,event,*a,**kw):
        ref=event.raw_ref
        if ref not in self.raw_lines or ref in self.dispositions:
            raise ObservationRefused("unmatched acceptance")
        result=self._accept(source,event,*a,**kw)
        self.dispositions[ref]="accepted" if result else "filtered"
        if result:
            self.accepted[ref]=deepcopy(event)
        return result

    def observe_dedup(self,events,*a,**kw):
        if set(e.raw_ref for e in events)!=set(self.accepted) or len(events)!=len(self.accepted):
            raise ObservationRefused("unmatched dedup cohort")
        result=self._dedup(events,*a,**kw)
        self.survivors={e.raw_ref:deepcopy(e) for e in result}
        if len(result)!=len(self.survivors):
            raise ObservationRefused("duplicate survivor")
        counts={k:1 for k in self.survivors}
        for ref,ev in self.accepted.items():
            if ref in self.survivors:
                self.dispositions[ref]="survivor"
                continue
            eligible=[s.raw_ref for s in result if _dedup_key(s)==_dedup_key(ev)
                      and not _should_not_dedup(s,ev)
                      and timedelta(0)<=ev.time-s.time<=timedelta(minutes=load_cleaning_config().dedup_time_window_minutes)]
            if len(eligible)!=1:
                raise ObservationRefused("ambiguous dedup disposition")
            counts[eligible[0]]+=1
            self.dispositions[ref]="dedup:"+eligible[0]
        if any(s.metadata.get("dedup_count")!=counts[s.raw_ref] for s in result):
            raise ObservationRefused("dedup cardinality disagreement")
        self.dedup_complete=True
        return result

    def observe_persist(self,event,**kw):
        ref=event.raw_ref
        if ref not in self.survivors or event!=self.survivors[ref] or ref in self.committed:
            raise ObservationRefused("unmatched sink survivor")
        row=self._persist(event,**kw)
        if row<=0:
            raise ObservationRefused("sink did not confirm material")
        self.committed[ref]=row
        return row

    def run_registry(self,*a,**kw):
        self.validate()
        if self.seal(get_conn())!=self.input_seal:
            raise ObservationRefused("fixture policy/mapping changed")
        buckets.reset_cache()
        sink._privacy_flags_cache=None
        self._accept,self._dedup,self._persist=registry.accept_event,registry.dedup_events,registry.persist_semantic_event
        registry.accept_event,registry.dedup_events,registry.persist_semantic_event=self.observe_accept,self.observe_dedup,self.observe_persist
        registry.register(self)
        try:
            yield from registry.read_all(*a,**kw)
        finally:
            registry.accept_event,registry.dedup_events,registry.persist_semantic_event=self._accept,self._dedup,self._persist
            self.propagate_checkpoint_failure(kw["failures"])

    def commit_cursors(self,*,failed=False):
        if failed or self.failed:
            super().commit_cursors(failed=True)
            return
        if self.completed:
            raise ObservationRefused("session repeated")
        self.completed=True
        conn=get_conn()
        try:
            self.validate()
            if (not self.dedup_complete or set(self.dispositions)!=set(self.raw_lines) or set(self.committed)!=set(self.survivors)
                    or set(self.expected)!=set(self._plans) or set(self.checkpoints)!=set(self._plans)
                    or conn.in_transaction or any(c.proposed is None or c.read_error for c in self.checkpoints.values())):
                raise ObservationRefused("incomplete transient disposition")
            conn.execute("BEGIN IMMEDIATE")
            try:
                if self.seal(conn)!=self.input_seal:
                    raise ObservationRefused("fixture policy/mapping changed")
                for loc,cp in self.checkpoints.items():
                    if cursor_stamp(conn,cp.cursor_source_id)!=self.expected[loc]:
                        raise ObservationRefused("expected cursor changed")
                for ref,event in self.survivors.items():
                    conn.execute("SAVEPOINT verify_existing_survivor")
                    try:
                        r=sink.persist_semantic_event_material_receipt(event,conn=conn,raise_when_blocked=True)
                        if r.status!="existing_exact" or r.row_id!=self.committed[ref]:
                            raise ObservationRefused("durable survivor missing or mismatched")
                    finally:
                        conn.execute("ROLLBACK TO verify_existing_survivor")
                        conn.execute("RELEASE verify_existing_survivor")
                now=datetime.now(timezone.utc).isoformat()
                for cp in self.checkpoints.values():
                    conn.execute("""INSERT INTO sync_cursors(source_id,cursor,last_success,last_error)
                        VALUES (?,?,?,NULL) ON CONFLICT(source_id) DO UPDATE SET
                        cursor=excluded.cursor,last_success=excluded.last_success,last_error=NULL""",
                        (cp.cursor_source_id,json.dumps(cp.proposed,sort_keys=True),now))
                    conn.execute("UPDATE sources SET last_sync=?,health='ok' WHERE id=?",(now,cp.cursor_source_id))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            self.outcome="published_verified_fixture_prefix"
        except Exception as exc:
            self.failed=True
            self.outcome="held_verified_prefix:"+str(exc)
            raise
