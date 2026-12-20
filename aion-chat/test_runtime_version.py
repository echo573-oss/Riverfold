"""版本入口只使用临时 SQLite 和临时 Git 仓库。"""
import sqlite3
import subprocess
from contextlib import closing

from fastapi import FastAPI
from fastapi.testclient import TestClient

import asset_manifest
import config
import database
from routes import runtime_version

URL = "/api/runtime-version"


def test_running_commit_is_pinned_but_db_and_assets_reflect_current_state(tmp_path, monkeypatch):
    assert config.DATA_DIR.resolve() != config.LIVE_DATA_DIR.resolve()
    assert config.DB_PATH.resolve().is_relative_to(config.DATA_DIR.resolve())
    assert database.DB_PATH.resolve().is_relative_to(config.DATA_DIR.resolve())

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgSign=false", *args], cwd=repo, text=True, timeout=30,
        ).strip()

    git("init", "-q")
    git("commit", "-qm", "first", "--allow-empty")
    app = FastAPI()
    app.include_router(runtime_version.router)
    original = git("rev-parse", "HEAD")
    app.state.running_code = runtime_version.capture_running_code(repo)
    assert app.state.running_code == (original, False)
    tracked = repo / "code.py"
    tracked.write_text("first = 1", encoding="utf-8")
    git("add", "code.py")
    git("commit", "-qm", "new")
    tracked.write_text("first = 2", encoding="utf-8")
    assert runtime_version.capture_running_code(repo) == (git("rev-parse", "HEAD"), True)

    db_path = tmp_path / "chat #测试.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    actual = database.SCHEMA_VERSION + 2
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(f"PRAGMA user_version = {actual}")
    static = tmp_path / "static"
    static.mkdir()
    js = static / "demo.js"
    js.write_text("const version = 1;", encoding="utf-8")
    monkeypatch.setattr(asset_manifest, "BASE_DIR", tmp_path)
    monkeypatch.setattr(asset_manifest, "PUBLIC_DIR", tmp_path / "public")
    monkeypatch.setattr(asset_manifest, "_CACHED_SIGNATURE", None)
    monkeypatch.setattr(asset_manifest, "_CACHED_MANIFEST", None)
    manifest = asset_manifest.get_client_asset_manifest()
    with TestClient(app, base_url="http://localhost:8080", client=("127.0.0.1", 1200)) as client:
        response = client.get(URL)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {
            "git_commit": original, "git_tracked_changes_at_start": False,
            "db_schema_version": actual, "db_schema_expected": database.SCHEMA_VERSION,
            "static_version": manifest["version"],
        }
        js.write_text("const version = 22;", encoding="utf-8")
        assert client.get(URL).json()["static_version"] != manifest["version"]
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == actual
    with TestClient(app, base_url="http://localhost:8080", client=("192.0.2.10", 1200)) as remote:
        assert remote.get(URL).status_code == 403


def test_missing_sources_are_not_replaced_by_expected_versions(tmp_path, monkeypatch):
    assert runtime_version.capture_running_code(tmp_path) == (None, None)
    db_path = tmp_path / "missing.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)

    def unavailable():
        raise FileNotFoundError

    monkeypatch.setattr(runtime_version, "get_client_asset_manifest", unavailable)
    app = FastAPI()
    app.include_router(runtime_version.router)
    with TestClient(app, base_url="http://localhost:8080", client=("127.0.0.1", 1200)) as client:
        response = client.get(URL)
        assert response.status_code == 503
        assert response.json()["db_schema_version"] is None
        assert response.json()["git_commit"] is None
        assert response.json()["static_version"] is None
    assert not db_path.exists()
