"""Chunked uploads: staging, workspace uploads and first-run backup migration."""

import io
import json
import shutil
import zipfile

import pytest

from app.data import migration, uploads
from app.data.workspace_data import WORKSPACE_ROOT

ID = "0123456789abcdef" * 2


@pytest.fixture(autouse=True)
def clean_staging():
    yield
    shutil.rmtree(uploads.STAGING_DIR, ignore_errors=True)


def _send(client, data: bytes, upload_id: str = ID, chunk: int = 4):
    for off in range(0, max(len(data), 1), chunk):
        r = client.post(
            f"/app/upload/chunk?id={upload_id}&offset={off}",
            content=data[off : off + chunk],
        )
        assert r.status_code == 200, r.text


def _manifest(name: str, size: int, upload_id: str = ID) -> str:
    return json.dumps([{"id": upload_id, "name": name, "size": size}])


class TestChunks:
    def test_chunks_are_assembled_in_order(self, client):
        _send(client, b"hello chunked world")
        item = uploads.parse_manifest(_manifest("x", 19))[0]
        assert uploads.staged_file(item).read_bytes() == b"hello chunked world"

    def test_retried_chunk_replaces_the_failed_attempt(self):
        uploads.append_chunk(ID, 0, b"aaaa")
        uploads.append_chunk(ID, 4, b"XXXX")
        assert uploads.append_chunk(ID, 4, b"bb") == 6
        item = {"id": ID, "name": "x", "size": 6}
        assert uploads.staged_file(item).read_bytes() == b"aaaabb"

    @pytest.mark.parametrize(
        "query",
        [
            "id=../../etc/passwd&offset=0",
            f"id={ID}&offset=99",  # gap
            f"id={ID}&offset=-1",
            f"id={ID}&offset=abc",
            f"id={ID}",
        ],
    )
    def test_bad_requests_are_refused(self, client, query):
        r = client.post(f"/app/upload/chunk?{query}", content=b"x")
        assert r.status_code == 400

    def test_size_limits(self, monkeypatch):
        monkeypatch.setattr(uploads, "MAX_CHUNK_BYTES", 4)
        with pytest.raises(uploads.UploadError):
            uploads.append_chunk(ID, 0, b"12345")
        monkeypatch.setattr(uploads, "MAX_UPLOAD_BYTES", 3)
        with pytest.raises(uploads.UploadError):
            uploads.append_chunk(ID, 0, b"1234")

    def test_cross_site_chunk_is_blocked(self, client):
        r = client.post(
            f"/app/upload/chunk?id={ID}&offset=0",
            content=b"x",
            headers={"Origin": "https://evil.example"},
        )
        assert r.status_code == 403

    @pytest.mark.parametrize("raw", ["{", "[1]", '[{"id": "x"}]', "5"])
    def test_invalid_manifest(self, raw):
        with pytest.raises(uploads.UploadError):
            uploads.parse_manifest(raw)


class TestWorkspaceUpload:
    def _post(self, client, subdir, files):
        return client.post(
            "/app/workspace/upload", data={"subdir": subdir, "files": files}
        )

    def test_file_lands_in_subdirectory(self, client):
        _send(client, b"content")
        r = self._post(client, "upload/", _manifest("a b.txt", 7))
        assert "Uploaded 1 file(s)" in r.text
        assert (WORKSPACE_ROOT / "upload" / "a b.txt").read_bytes() == b"content"
        assert not list(uploads.STAGING_DIR.glob("*"))

    def test_path_traversal_is_refused(self, client, sandbox):
        _send(client, b"evil")
        r = self._post(client, "../memory", _manifest("a", 4))
        assert "Invalid subdirectory path" in r.text
        assert not (sandbox / "memory" / "a").exists()

    def test_directory_part_of_file_name_is_dropped(self, client, sandbox):
        _send(client, b"evil")
        self._post(client, "", _manifest("../../memory/state.json", 4))
        assert (WORKSPACE_ROOT / "state.json").read_bytes() == b"evil"
        assert (sandbox / "memory" / "state.json").read_bytes() != b"evil"

    def test_incomplete_upload_is_reported(self, client):
        _send(client, b"half")
        r = self._post(client, "", _manifest("half.bin", 8))
        assert "incomplete" in r.text
        assert not (WORKSPACE_ROOT / "half.bin").exists()

    def test_file_name_is_escaped(self, client):
        r = self._post(client, "", _manifest("<img src=x>", 4))
        assert "<img src=x>" not in r.text

    def test_no_files(self, client):
        assert "No files selected" in self._post(client, "", "").text


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.txt", "x")
    return buf.getvalue()


class TestFirstRun:
    NAME = "agent_full_backup_20260101.zip"

    @pytest.fixture(autouse=True)
    def fresh_agent(self, sandbox, monkeypatch):
        state = sandbox / "memory" / "state.json"
        saved = state.read_text()
        state.write_text(json.dumps({"cycle_number": 0, "agent_status": "idle"}))
        self.goals = sandbox / "memory" / "goal.json"
        self.config = sandbox / "memory" / "portal_config.json"
        self.goals.unlink(missing_ok=True)
        self.config.unlink(missing_ok=True)
        from app import first_run
        from app.data import _cache_clear_all, portal_config

        monkeypatch.setattr(portal_config, "login_enabled", lambda: True)

        _cache_clear_all()
        self.started = []
        monkeypatch.setattr(
            first_run,
            "trigger_bootstrap_heartbeat",
            lambda: self.started.append(1) or {"ok": True},
        )
        yield
        state.write_text(saved)
        self.goals.unlink(missing_ok=True)
        self.config.unlink(missing_ok=True)
        shutil.rmtree(migration.BACKUP_DIR, ignore_errors=True)
        _cache_clear_all()

    def _goals(self):
        # The startup check creates an empty goal.json.
        return json.loads(self.goals.read_text()) if self.goals.exists() else []

    def _start(self, client, **data):
        return client.post("/app/first-run/start", data={"tz": "Asia/Tokyo", **data})

    def test_setup_screen_offers_goal_and_backup(self, client):
        page = client.get("/app/").text
        assert 'name="first_goal"' in page and 'data-chunk-name="backup"' in page

    def test_goal_only(self, client):
        r = self._start(client, first_goal="Watch my stocks")
        assert "bootstrapping" in r.text and self.started
        assert json.loads(self.config.read_text()) == {"timezone": "Asia/Tokyo"}

    def test_empty_submission_is_refused(self, client):
        assert "enter a goal, or upload" in self._start(client).text
        assert not self.started and not self._goals()

    def test_backup_starts_migration(self, client):
        data = _zip_bytes()
        _send(client, data, chunk=64)
        r = self._start(client, backup=_manifest(self.NAME, len(data)))
        dest = migration.BACKUP_DIR / self.NAME
        assert "migrating" in r.text and self.started
        assert dest.read_bytes() == data
        config = json.loads(self.config.read_text())
        assert config["bootstrap_backup_path"] == str(dest)
        assert self.NAME in self.goals.read_text()

    def test_typed_goal_is_kept_with_a_backup(self, client):
        data = _zip_bytes()
        _send(client, data, chunk=64)
        self._start(
            client, first_goal="skip rebuild", backup=_manifest(self.NAME, len(data))
        )
        assert "skip rebuild" in self.goals.read_text()

    @pytest.mark.parametrize(
        "name,data,message",
        [
            ("other.zip", _zip_bytes(), "must match"),
            (NAME, b"not a zip", "not a valid zip"),
        ],
    )
    def test_bad_backup_is_refused(self, client, name, data, message):
        _send(client, data, chunk=64)
        r = self._start(client, backup=_manifest(name, len(data)))
        assert message in r.text
        assert not self.started and not self._goals()
        assert not list(uploads.STAGING_DIR.glob("*"))

    def test_existing_backup_is_not_overwritten(self, client):
        migration.BACKUP_DIR.mkdir(parents=True)
        (migration.BACKUP_DIR / self.NAME).write_text("original")
        data = _zip_bytes()
        _send(client, data, chunk=64)
        r = self._start(client, backup=_manifest(self.NAME, len(data)))
        assert "already exists" in r.text
        assert (migration.BACKUP_DIR / self.NAME).read_text() == "original"
