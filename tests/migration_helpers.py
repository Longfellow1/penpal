"""Build genuine historical schemas for migration tests, without forging version stamps."""
from penpal.store import migrations


def create_schema_through(conn, version: int, monkeypatch) -> None:
    assert 0 < version <= migrations.SCHEMA_VERSION
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = '_schema_version'").fetchone() is None
    with monkeypatch.context() as scoped:
        scoped.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:version])
        migrations.run_migrations(conn)
    assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == version
