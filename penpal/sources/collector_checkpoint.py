"""Isolated H1b committed-prefix checkpoint experiment (not native ingress)."""
from __future__ import annotations

from datetime import datetime, timezone
import json

from penpal.capture.capture_control import source_writes_allowed
from penpal.sources.collector_observation import BoundedObservationOwner,ObservationRefused,Checkpoint
from penpal.store.db import get_conn
from penpal.store.sync_repo import ensure_source


def cursor_stamp(conn, source_id):
    row = conn.execute(
        """SELECT s.id,s.type,s.locator,c.source_id,c.cursor,c.last_success,c.last_error
           FROM sources s LEFT JOIN sync_cursors c ON s.id=c.source_id WHERE s.id=?""",
        (source_id,),
    ).fetchone()
    if row is None:
        raise ObservationRefused("source registration missing")
    return tuple(row)


def strict_cursor(stamp):
    raw=stamp[4]
    if raw is None:
        return {}
    try:
        result=json.loads(raw)
    except (ValueError,TypeError) as exc:
        raise ObservationRefused("unreadable expected cursor") from exc
    if not isinstance(result,dict):
        raise ObservationRefused("unreadable expected cursor")
    return result


class CheckpointOwner(BoundedObservationOwner):
    """One transaction compares/publishes the whole lane's cursor proposals.

    Canonical rows were already individually committed by the stock registry.
    This proof does not establish a durable material receipt, source generation
    identity, ABA prevention, or opened-file prefix coverage.
    """
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.expected={}
        self.outcome="pending"

    def _start_checkpoint(self,slot):
        # Single registration step; an extra ensure_source can consume an
        # autoincrement ID even for ON CONFLICT DO NOTHING in SQLite.
        owner_id=ensure_source(self.name,slot.locator)
        stamp=cursor_stamp(get_conn(),owner_id)
        if stamp[:3]!=(owner_id,self.name,slot.locator):
            raise ObservationRefused("registration mismatch")
        initial=strict_cursor(stamp)
        self.expected[slot.locator]=stamp
        return Checkpoint(slot,owner_id,initial)

    def commit_cursors(self,*,failed=False):
        if self.completed:
            self.outcome="refused_reuse"
            self.failed=True
            raise ObservationRefused("session repeated")
        if failed or self.failed:
            self.outcome="held_read_or_material_failure"
            super().commit_cursors(failed=True)
            return
        self.completed=True
        conn=get_conn()
        try:
            if conn.in_transaction:
                raise ObservationRefused("open transaction")
            # Only successful bounded fixture observations are eligible.
            if (set(self.expected)!=set(self._plans)
                    or set(self.checkpoints)!=set(self._plans)
                    or any(c.proposed is None or c.read_error for c in self.checkpoints.values())):
                raise ObservationRefused("incomplete proposals")
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not source_writes_allowed(self.name,conn=conn):
                    raise ObservationRefused("source write disabled")
                # Compare all exact registrations and cursor stamps before any
                # update; comparison and cursor group publication are atomic.
                for loc,c in self.checkpoints.items():
                    current=cursor_stamp(conn,c.cursor_source_id)
                    if current!=self.expected[loc]:
                        raise ObservationRefused("expected cursor changed")
                now=datetime.now(timezone.utc).isoformat()
                for c in self.checkpoints.values():
                    conn.execute(
                        """INSERT INTO sync_cursors(source_id,cursor,last_success,last_error)
                           VALUES (?,?,?,NULL)
                           ON CONFLICT(source_id) DO UPDATE SET
                           cursor=excluded.cursor,last_success=excluded.last_success,last_error=NULL""",
                        (c.cursor_source_id,json.dumps(c.proposed,sort_keys=True),now))
                    conn.execute(
                        "UPDATE sources SET last_sync=?,health='ok' WHERE id=?",
                        (now,c.cursor_source_id))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            self.outcome="published_cursor_group"
        except Exception as exc:
            self.outcome="held_expected_cursor_changed" if str(exc)=="expected cursor changed" else "held_checkpoint_error"
            self.failed=True
            # Upstream registry swallows this exception. The isolated scheduler
            # adapter MUST inspect outcome and set its failure set before window save.
            raise

    def propagate_checkpoint_failure(self,failures):
        """Required after read_all fully drains, before scheduler window save."""
        if self.failed or self.outcome.startswith("held_"):
            failures.add(self.name)
