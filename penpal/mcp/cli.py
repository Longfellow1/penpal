from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
import sqlite3
from pathlib import Path

import click

from penpal.config import Config
from penpal.i18n import T
from penpal.mcp.auth import CLIENT_ENV, TOKEN_ENV
from penpal.store.db import DatabaseSchemaTooNewError, init_db, read_schema_version, canonical_supported_schema
from penpal.store.migrations import SCHEMA_VERSION

HOSTS = ("claude", "codex", "cursor", "generic")
EGRESS_NOTICE = "提示：Penpal 返回给该 AI 的内容会进入它的对话，并可能发送到该 AI 的云端模型服务。"


@click.group(name="mcp", help="Penpal MCP server and client access.")
def mcp_group() -> None:
    pass


def _penpal_executable() -> str:
    """Absolute path of the running penpal, so the written config works outside the shell PATH."""
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0 and os.path.basename(argv0) == "penpal" and os.path.isfile(argv0):
        return os.path.abspath(argv0)
    beside_python = os.path.join(os.path.dirname(sys.executable), "penpal")
    if os.path.isfile(beside_python):
        return beside_python
    found = shutil.which("penpal")
    return os.path.abspath(found) if found else "penpal"


def _host_config_lines(host: str, exe: str, token: str, client_id: str) -> list[str]:
    from penpal.mcp.auth import CLIENT_ENV, TOKEN_ENV

    server = {"command": exe, "args": ["mcp", "serve"], "env": {TOKEN_ENV: token, CLIENT_ENV: client_id}}
    json_block = json.dumps({"mcpServers": {"penpal": server}}, indent=2)
    if host == "claude":
        return [
            "Claude Code (CLI):\n",
            f"  claude mcp add penpal -e {TOKEN_ENV}={token} -e {CLIENT_ENV}={client_id} -- {shlex.quote(exe)} mcp serve\n",
            ".mcp.json / claude_desktop_config.json snippet:\n",
            json_block,
        ]
    if host == "codex":
        # json.dumps yields TOML-compatible basic strings for these plain values.
        return [
            "Codex CLI: add this block to ~/.codex/config.toml:\n",
            "[mcp_servers.penpal]",
            f"command = {json.dumps(exe)}",
            'args = ["mcp", "serve"]',
            f"env = {{ {TOKEN_ENV} = {json.dumps(token)}, {CLIENT_ENV} = {json.dumps(client_id)} }}\n",
            "Or run this command (注意：它会把 token 记入 shell 历史；若 shell 设置了 HIST_IGNORE_SPACE，可在命令前加一个空格):\n",
            f"  codex mcp add penpal --env {TOKEN_ENV}={token} --env {CLIENT_ENV}={client_id} -- {shlex.quote(exe)} mcp serve\n",
        ]
    if host == "cursor":
        # Cursor's docs list "type": "stdio" for stdio servers (the example omits it); explicit is harmless.
        cursor_server = {"type": "stdio", **server}
        cursor_block = json.dumps({"mcpServers": {"penpal": cursor_server}}, indent=2)
        return [
            "Cursor: write this JSON to ~/.cursor/mcp.json (all projects) or .cursor/mcp.json (one project):\n",
            cursor_block,
        ]
    return ["Generic MCP client (JSON snippet):\n", json_block]


def grant_output_lines(
    client_id: str,
    scope: str,
    token: str,
    host: str,
    exe: str,
    *,
    buckets: tuple[str, ...] | list[str] = (),
    sources: tuple[str, ...] | list[str] | None = None,
    enabled_sources: tuple[str, ...] | list[str] | None = None,
) -> list[str]:
    """What `penpal mcp grant` prints after creating a grant (shared with the HUD, which shows it once)."""
    from penpal.mcp.grant_notice import enabled_coding_agent_sources, work_project_notice

    lines = [f"Granted client '{client_id}' ({scope}). Token (shown once, only its hash is stored):\n", f"  {token}\n"]
    lines.extend(_host_config_lines(host, exe, token, client_id))
    lines.append("\nBoth values are required; a call without the matching client id is denied.")
    notice = work_project_notice(
        buckets, sources,
        enabled_coding_agent_sources() if enabled_sources is None else enabled_sources,
    )
    if notice:
        lines.append(notice)
    lines.append(EGRESS_NOTICE)
    lines.append("Keep the config file readable by your user only. Revoke with: penpal mcp revoke " + client_id)
    return lines


def rotate_output_lines(
    client_id: str,
    token: str,
    exe: str,
    *,
    buckets: tuple[str, ...] | list[str] = (),
    sources: tuple[str, ...] | list[str] | None = None,
    enabled_sources: tuple[str, ...] | list[str] | None = None,
) -> list[str]:
    """What `penpal mcp rotate` prints (shared with the HUD, which shows it once)."""
    from penpal.mcp.grant_notice import enabled_coding_agent_sources, work_project_notice

    server = {"command": exe, "args": ["mcp", "serve"], "env": {TOKEN_ENV: token, CLIENT_ENV: client_id}}
    lines = [
        f"Rotated token for '{client_id}'. The previous token is now invalid. New token (shown once):\n",
        f"  {token}\n",
        "Claude Code (CLI):\n",
        f"  claude mcp add penpal -e {TOKEN_ENV}={token} -e {CLIENT_ENV}={client_id} -- {shlex.quote(exe)} mcp serve\n",
        ".mcp.json / claude_desktop_config.json snippet:\n",
        json.dumps({"mcpServers": {"penpal": server}}, indent=2),
    ]
    notice = work_project_notice(
        buckets, sources,
        enabled_coding_agent_sources() if enabled_sources is None else enabled_sources,
    )
    if notice:
        lines.append(notice)
    return lines


def _older_daemon_holds_database(db_path) -> int | None:
    """Schema of the database when a running daemon of an older release is using it, else None.

    Migrating then would stop that daemon ("schema too new") until it is upgraded, so the MCP
    server must not migrate. A daemon of this release migrates the database itself on start."""
    recorded = read_schema_version(db_path)
    if not recorded or recorded >= SCHEMA_VERSION:
        return None
    from penpal.runtime.evaluate import live_daemon_record

    record = live_daemon_record()
    if record is None or record.database_schema_version >= SCHEMA_VERSION:
        return None
    return recorded


@mcp_group.command("serve", help="Run the MCP server over stdio (env PENPAL_TOKEN + PENPAL_CLIENT).")
@click.option("--experimental-event-preview", is_flag=True, default=False,
              help="Opt in to the captured evidence navigator prototype (read-only, not verified event grouping).")
@click.option("--recorded-event-preview-lineage",type=click.Path(path_type=Path),
              help="Isolated existing compatible lifecycle declaration preview (read-only).")
@click.option("--experimental-judgment-assets", is_flag=True, default=False,
              help="Opt in to explicit unreviewed judgment asset creation and listing.")
@click.option("--experimental-trace-rollup", is_flag=True, default=False,
              help="Opt in to read-only anchored stored trace aggregation.")
@click.option("--experimental-time-projection-manifest", type=click.Path(path_type=Path),
              help="Explicit local owner manifest for indexed trace rollup.")
def serve_command(experimental_event_preview: bool = False, experimental_judgment_assets: bool = False,
                  experimental_trace_rollup: bool = False, experimental_time_projection_manifest=None,
                  recorded_event_preview_lineage=None) -> None:
    if recorded_event_preview_lineage is not None:
        if (experimental_event_preview or experimental_judgment_assets or experimental_trace_rollup
                or experimental_time_projection_manifest is not None):
            raise click.ClickException("Use one isolated recorded preview opt-in.")
        from penpal.sources.recorded_lifecycle_access import _home,_lineage
        from penpal.store.recorded_stage import ManagedLineage
        from penpal.store.db import bind_existing_compatible_v2
        from penpal.mcp import tools
        from penpal.mcp.server import serve_stdio
        try:
            _home()
            if os.environ.get("PENPAL_DEV")=="1":raise ValueError("isolated preview requires stable config path")
            handle=ManagedLineage.retirement_handle(_lineage(recorded_event_preview_lineage))
            from penpal.utils.paths import read_only_data_dir_resolution
            with read_only_data_dir_resolution():
                cfg=Config.load(rewrite_legacy=False)
                bind_existing_compatible_v2(cfg.db_path_expanded)
            tools.configure(mask_emails=cfg.privacy.redact_emails,mask_phones=cfg.privacy.redact_phones)
        except (OSError,RuntimeError,ValueError,sqlite3.Error):
            raise click.ClickException("Existing isolated compatible lifecycle store required.") from None
        serve_stdio(parent_pid=os.getppid(),experimental_event_preview=True,lifecycle_preview_lineage=handle)
        return
    if experimental_time_projection_manifest is not None and not experimental_trace_rollup:
        raise click.ClickException("The projection requires --experimental-trace-rollup.")
    parent_pid = os.getppid()
    from penpal.mcp import tools
    from penpal.mcp.server import serve_stdio

    cfg = Config.load()
    tools.configure(mask_emails=cfg.privacy.redact_emails, mask_phones=cfg.privacy.redact_phones)
    from penpal.utils.paths import DatabasePathConflict
    try:
        db_path = cfg.db_path_expanded
        older = _older_daemon_holds_database(db_path)
    except DatabasePathConflict as exc:
        click.echo(f"DB_PATH_CONFLICT: {exc}", err=True)
        raise click.exceptions.Exit(1) from exc
    if older is not None:
        click.echo(
            T(
                f"Penpal 后台服务比这个 MCP 服务器旧（数据库 v{older}，这里需要 v{SCHEMA_VERSION}）。"
                "为避免后台停止记录，这里不升级数据库。请先升级并重启后台服务"
                "（Homebrew：brew upgrade longfellow1/penpal/penpal，然后 penpal restart），再重新打开 AI 助手。",
                f"The Penpal background service is older than this MCP server (database v{older}, this needs v{SCHEMA_VERSION}). "
                "To keep it recording, the database is not upgraded here. Upgrade and restart the background service "
                "(Homebrew: brew upgrade longfellow1/penpal/penpal, then penpal restart), then reopen your AI assistant.",
            ),
            err=True,
        )
        raise click.exceptions.Exit(1)
    try:
        init_db(db_path)
    except DatabasePathConflict as exc:
        click.echo(f"DB_PATH_CONFLICT: {exc}", err=True)
        raise click.exceptions.Exit(1) from exc
    except DatabaseSchemaTooNewError as exc:
        click.echo(
            T(
                f"数据库版本 {exc.recorded} 高于当前支持的版本 {exc.supported}；请升级 Penpal。",
                f"Database schema {exc.recorded} is newer than supported version {exc.supported}; please upgrade Penpal.",
            ),
            err=True,
        )
        raise click.exceptions.Exit(1) from exc
    opts = {}
    if experimental_event_preview:
        opts["experimental_event_preview"] = True
    if experimental_judgment_assets:
        opts["experimental_judgment_assets"] = True
    if experimental_trace_rollup:
        opts["experimental_trace_rollup"] = True
    if experimental_time_projection_manifest is not None:
        from penpal.store.time_projection_manifest import load_manifest
        try:
            opts["projection_generations"] = load_manifest(experimental_time_projection_manifest)
        except (OSError, ValueError, TypeError):
            raise click.ClickException("Invalid or unavailable projection manifest.") from None
    serve_stdio(parent_pid=parent_pid, **opts)


@mcp_group.command("prepare-time-projection", help="Explicitly prepare local indexed trace lanes.")
@click.option("--scope", multiple=True, required=True, help="Exact source:bucket lane; repeat for more lanes.")
@click.option("--manifest", type=click.Path(path_type=Path), required=True)
@click.option("--max-batches", type=click.IntRange(1, 1000), default=100, show_default=True)
@click.option("--resume", is_flag=True, help="Continue the manifest's existing generations.")
def prepare_time_projection(scope, manifest, max_batches, resume):
    from penpal.store import event_time as et
    from penpal.store.db import get_conn
    from penpal.store.time_projection_manifest import MAX_LANES, create_manifest, load_manifest
    from penpal.utils.paths import DatabasePathConflict

    try:
        lanes = {et._scope_args(*item.rsplit(":", 1)) for item in scope}
        if not 0 < len(lanes) <= MAX_LANES:
            raise ValueError("invalid lanes")
        path = Config.load().db_path_expanded
        recorded=read_schema_version(path)
        if recorded is None or recorded < SCHEMA_VERSION or recorded != canonical_supported_schema(path,recorded):
            raise ValueError("current schema required")
        init_db(path)
        conn = get_conn()
        if resume:
            generations = load_manifest(manifest)
            if set(generations) != lanes:
                raise ValueError("manifest scopes differ")
        else:
            if manifest.exists() or manifest.is_symlink():
                raise ValueError("manifest already exists")
            conn.execute("BEGIN IMMEDIATE")
            try:
                generations = {lane: et.begin_scope(conn, *lane) for lane in sorted(lanes)}
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            create_manifest(manifest, generations)
        ready = False
        for _ in range(max_batches):
            ready = True
            for lane, generation in generations.items():
                conn.execute("BEGIN IMMEDIATE")
                try:
                    state = et.rebuild_batch(conn, *lane, generation)
                    if state["status"] == "unknown":
                        raise ValueError("manifest generation unavailable")
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                ready &= state["status"] == "ready"
            if ready:
                break
        click.echo(json.dumps({"status": "ready" if ready else "incomplete"}))
        if not ready:
            raise click.exceptions.Exit(2)
    except (OSError, TypeError, ValueError, sqlite3.Error, DatabasePathConflict):
        raise click.ClickException("Projection preparation failed; verify the local manifest and database.") from None


@mcp_group.command("grant", help="Authorize an AI client: creates a token (shown once) and prints connection config.")
@click.argument("client_id")
@click.option("--buckets", default="Work", show_default=True,
              help="Comma-separated buckets the client may read: Work,Personal,Private,Financial.")
@click.option("--sources", default=None, help="Comma-separated source names (default: every source inside the buckets).")
@click.option("--operations", default="read", show_default=True, help="Comma-separated: read[,write].")
@click.option("--purpose", default=None, help="Why this client needs access (shown in 'mcp list').")
@click.option("--expires-in-days", type=click.IntRange(min=1), default=None, help="Grant expires after N days.")
@click.option("--host", type=click.Choice(HOSTS), default="claude", show_default=True,
              help="Which AI client's connection config to print.")
def grant_command(client_id: str, buckets: str, sources: str | None, operations: str,
                  purpose: str | None, expires_in_days: int | None, host: str) -> None:
    from datetime import datetime, timedelta, timezone

    from penpal.mcp.auth import create_grant

    init_db(Config.load().db_path_expanded)
    expires_at = datetime.now(timezone.utc) + timedelta(days=expires_in_days) if expires_in_days else None
    try:
        token = create_grant(
            client_id,
            buckets=buckets.split(","),
            sources=sources.split(",") if sources is not None else None,
            operations=operations.split(","),
            purpose=purpose,
            expires_at=expires_at,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    scope = f"buckets={buckets}, sources={sources or 'all in buckets'}, operations={operations}"
    for line in grant_output_lines(
        client_id, scope, token, host, _penpal_executable(),
        buckets=buckets.split(","), sources=sources.split(",") if sources is not None else None,
    ):
        click.echo(line)


@mcp_group.command("revoke", help="Revoke all active tokens of a client.")
@click.argument("client_id")
def revoke_command(client_id: str) -> None:
    from penpal.mcp.auth import revoke_grants

    init_db(Config.load().db_path_expanded)
    count = revoke_grants(client_id)
    click.echo(f"Revoked {count} grant(s) for '{client_id}'.")


@mcp_group.command("list", help="List client grants (never shows tokens).")
def list_command() -> None:
    from penpal.mcp.auth import list_grants
    from penpal.mcp.grant_notice import enabled_coding_agent_sources, work_project_notice

    init_db(Config.load().db_path_expanded)
    enabled_sources = enabled_coding_agent_sources()
    for g in list_grants():
        state = f"revoked {g['revoked_at']}" if g["revoked_at"] else "active"
        scope = f"buckets={g['buckets']} sources={g['sources'] or 'all'} ops={g['operations']}"
        expiry = f" expires {g['expires_at']}" if g["expires_at"] else ""
        click.echo(f"{g['id']}\t{g['client_id']}\t{g['created_at']}\t{state}\t{scope}{expiry}")
        if not g["revoked_at"]:
            try:
                grant_buckets = json.loads(g["buckets"] or "[]")
                grant_sources = json.loads(g["sources"]) if g["sources"] else None
            except (TypeError, ValueError):
                continue
            notice = work_project_notice(grant_buckets, grant_sources, enabled_sources)
            if notice:
                click.echo(f"  {notice}")


@mcp_group.command("rotate", help="Issue a new token for a client's grant (same scope). The old token stops working at once.")
@click.argument("client_id")
def rotate_command(client_id: str) -> None:
    from penpal.mcp.auth import active_grants, rotate_grant
    from penpal.mcp.grant_notice import enabled_coding_agent_sources

    init_db(Config.load().db_path_expanded)
    try:
        token = rotate_grant(client_id)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    grant = next((g for g in active_grants() if g["client_id"] == client_id), None)
    for line in rotate_output_lines(
        client_id, token, shutil.which("penpal") or "penpal",
        buckets=grant["buckets"] if grant else (), sources=grant["sources"] if grant else None,
        enabled_sources=enabled_coding_agent_sources(),
    ):
        click.echo(line)


@mcp_group.command("audit", help="Show recent MCP calls (allowed and denied). Never contains queries or tokens.")
@click.option("--limit", type=click.IntRange(min=1), default=50, show_default=True)
def audit_command(limit: int) -> None:
    from penpal.mcp.audit import recent

    init_db(Config.load().db_path_expanded)
    for r in recent(limit):
        count = "" if r["result_count"] is None else f" results={r['result_count']}"
        click.echo(
            f"{r['ts']}\t{r['client_id']}\t{r['tool']}\t{r['decision']}\t{r['reason_code']}\t"
            f"scope={r['scope'] or '-'}{count}"
        )
