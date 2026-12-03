from pathlib import Path

from sqlalchemy import create_engine, text

from voiceflow.cloud import managed_state
from voiceflow.config import snippets
from voiceflow.core import history


def test_committed_migration_contains_real_managed_schema():
    migration = (
        Path(__file__).parents[1] / "migrations" / "001_initial_schema.sql"
    ).read_text(encoding="utf-8")

    for table in ("entries", "uploads", "snippets", "app_settings"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in migration
    assert "REFERENCES entries(id)" in migration
    assert "uploads_history_id_idx" in migration


def test_migration_discovery_ignores_macos_sidecar_files():
    discovered = sorted(managed_state._MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))

    assert [path.name for path in discovered] == [
        "001_initial_schema.sql",
        "002_account_sessions.sql",
        "003_account_ownership.sql",
        "004_desktop_codes.sql",
        "005_live_snapshots.sql",
    ]


def test_account_schema_migrations_require_their_deployment_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("HUSH_SERVER_MODE", "cloud")
    monkeypatch.delenv("HUSH_ACCOUNT_PREVIEW", raising=False)
    monkeypatch.delenv("HUSH_ACCOUNT_MODE", raising=False)
    monkeypatch.setattr(managed_state, "_MIGRATIONS_DIR", tmp_path)
    versions = [
        "001_initial_schema.sql", "002_account_sessions.sql",
        "003_account_ownership.sql", "004_desktop_codes.sql",
    ]
    for version in versions:
        (tmp_path / version).write_text("SELECT 1;", encoding="utf-8")
    store = object.__new__(managed_state.ManagedState)
    monkeypatch.setattr(store, "_verify_runtime_role", lambda _connection: None)
    engine = create_engine("sqlite://")
    store._engine = engine

    def applied_versions():
        with engine.connect() as connection:
            return list(connection.execute(text("SELECT version FROM schema_migrations ORDER BY version")).scalars())

    try:
        with engine.connect() as connection:
            connection.connection.create_function("pg_advisory_xact_lock", 1, lambda _key: None)
        store.apply_migrations()
        assert applied_versions() == versions[:1]
        assert not store._ownership_migrated

        monkeypatch.setenv("HUSH_ACCOUNT_PREVIEW", "1")
        store.apply_migrations()
        assert applied_versions() == versions[:2]
        assert not store._ownership_migrated

        monkeypatch.setenv("HUSH_ACCOUNT_MODE", "1")
        store.apply_migrations()
        assert applied_versions() == versions

        monkeypatch.delenv("HUSH_ACCOUNT_MODE")
        store.apply_migrations()
        assert applied_versions() == versions
        assert store._ownership_migrated
    finally:
        engine.dispose()


def test_original_filename_is_display_only_and_sanitized():
    assert managed_state._safe_original_filename("../../team/audio?.wav") == "audio_.wav"
    assert managed_state._safe_original_filename("") == "recording.wav"


def test_history_delegates_to_managed_store(monkeypatch):
    calls = []

    class Store:
        def save_entry(self, **values):
            calls.append(values)
            return 42

        def get_entries(self, limit, offset):
            return [{"id": 42, "clean": "Managed."}]

    store = Store()
    monkeypatch.setattr(history, "_managed_store", lambda: store)

    entry_id = history.save_entry(
        raw="managed",
        clean="Managed.",
        app="Web upload",
        client_id="web-upload",
    )

    assert entry_id == 42
    assert calls[0]["status"] == "final"
    assert history.get_entries() == [{"id": 42, "clean": "Managed."}]


def test_snippet_mutations_delegate_to_managed_store(monkeypatch):
    stored = []

    class Store:
        def upsert_snippet(self, name, shortcut, normalized, expanded):
            stored.append((name, shortcut, normalized, expanded))

        def list_snippets(self):
            return [{"name": "Greeting", "shortcut": "Hello!", "text": "Hello there."}]

    store = Store()
    monkeypatch.setattr(snippets, "_managed_store", lambda: store)

    result = snippets.add_snippet("Greeting", "Hello!", "Hello there.")

    assert stored == [("Greeting", "Hello!", "hello", "Hello there.")]
    assert result[0]["text"] == "Hello there."
