"""Private explicit isolated owner command; not registered in ordinary CLI.

Use only in disposable workspace for staged package acceptance.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path

import click

from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recorded_cohort import CohortRecorder
from penpal.sources.recorded_control import owner_enroll,owner_activate,preview_release,commit_release
from penpal.store.db import init_db
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.store.recorded_stage import ManagedLineage,prepare,prepared_scope,restore,StagedBackup


def _contained(root,path,*,exists=False):
    target=path.resolve()
    if target!=path or not target.is_relative_to(root) or (exists and not target.exists()):
        raise click.ClickException("explicit disposable workspace path required")
    return target


def _confirm(actual,expected):
    if actual!=expected:
        raise click.ClickException("explicit owner confirmation mismatch")


def _run(fn):
    try:return fn()
    except (RecordingRefused,RuntimeError,OSError,ValueError) as exc:
        raise click.ClickException(str(exc)) from None


@click.group()
@click.option("--workspace",type=click.Path(exists=True,file_okay=False,path_type=Path),required=True)
@click.option("--db",type=click.Path(exists=True,dir_okay=False,path_type=Path),required=True)
@click.option("--lineage",type=click.Path(dir_okay=False,path_type=Path),required=True)
@click.pass_context
def owner_cli(ctx,workspace,db,lineage):
    root=workspace.resolve()
    if os.environ.get("PENPAL_ISOLATED")!="1" or root!=workspace:
        raise click.ClickException("isolated staged command unavailable")
    ctx.obj=(root,_contained(root,db,exists=True),_contained(root,lineage))


@owner_cli.command("prepare")
@click.option("--confirm",required=True)
@click.pass_obj
def prepare_command(obj,confirm):
    _,db,path=obj
    _confirm(confirm,str(db))
    def action():
        init_db(db)
        lineage=ManagedLineage(path,create=True)
        b=prepare(lineage)
        click.echo(json.dumps({"database":str(b.database),"backup":str(b.path),"sha256":b.sha256}))
    _run(action)


def _adapter(root,source_home,instance):
    home=_contained(root,source_home,exists=True)
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    chosen=adapter.select_recorded_instance(instance)
    # Also constrain the actual native file to this disposable workspace.
    _contained(root,Path(chosen.metadata["root"]),exists=True)
    return adapter


@owner_cli.command("enroll")
@click.option("--material-id",type=int,required=True)
@click.option("--cursor-id",type=int,required=True)
@click.option("--schema",required=True)
@click.option("--instance",required=True)
@click.option("--source-home",type=click.Path(exists=True,file_okay=False,path_type=Path),required=True)
@click.option("--confirm",required=True)
@click.pass_obj
def enroll_command(obj,material_id,cursor_id,schema,instance,source_home,confirm):
    root,db,path=obj;_confirm(confirm,instance)
    def action():
        lineage=ManagedLineage(path)
        with prepared_scope(db,lineage):
            init_db(db)
            enrollment=owner_enroll(CohortRecorder(lineage),_adapter(root,source_home,instance),
                                    instance,material_id,cursor_id,schema)
            click.echo(json.dumps({"pending_enrollment":enrollment}))
    _run(action)


@owner_cli.command("activate")
@click.option("--enrollment",required=True)
@click.option("--partition",required=True)
@click.option("--instance",required=True)
@click.option("--source-home",type=click.Path(exists=True,file_okay=False,path_type=Path),required=True)
@click.option("--confirm",required=True)
@click.pass_obj
def activate_command(obj,enrollment,partition,instance,source_home,confirm):
    root,db,path=obj;_confirm(confirm,enrollment+"|"+partition)
    def action():
        lineage=ManagedLineage(path)
        with prepared_scope(db,lineage):
            init_db(db)
            result=owner_activate(CohortRecorder(lineage),_adapter(root,source_home,instance),instance,enrollment,partition)
            click.echo(json.dumps({"receipt":result.receipt,"captured":result.events}))
    _run(action)


@owner_cli.command("release")
@click.option("--enrollment",required=True)
@click.option("--cursor-id",type=int)
@click.option("--confirmation",default=None)
@click.pass_obj
def release_command(obj,enrollment,cursor_id,confirmation):
    _,db,path=obj
    def action():
        lineage=ManagedLineage(path)
        with prepared_scope(db,lineage):
            init_db(db)
            recorder=CohortRecorder(lineage)
            plan=preview_release(recorder,enrollment,cursor_id=cursor_id)
            if confirmation is None:
                click.echo(json.dumps(asdict(plan)))
                return
            _confirm(confirmation,plan.confirmation)
            click.echo(json.dumps({"released":True,"coverage":commit_release(recorder,plan)}))
    _run(action)


@owner_cli.command("rollback")
@click.option("--backup",type=click.Path(exists=True,dir_okay=False,path_type=Path),required=True)
@click.option("--sha256",required=True)
@click.option("--confirm",required=True)
@click.pass_obj
def rollback_command(obj,backup,sha256,confirm):
    root,db,path=obj;_confirm(confirm,sha256)
    def action():
        lineage=ManagedLineage(path)
        with prepared_scope(db,lineage):
            init_db(db)
            restore(lineage,StagedBackup(db,_contained(root,backup,exists=True),sha256))
        click.echo(json.dumps({"restored_default_schema":45}))
    _run(action)


if __name__=="__main__":
    owner_cli()
