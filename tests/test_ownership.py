"""Phase 4: job ownership — users only see and act on their own downloads."""

from __future__ import annotations

import logging
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from core import passwords
from models.download import DownloadJob, JobStatus
from services.download_manager import Actor, DownloadManager, JobNotFoundError, NotAllowedError
from services.job_repository import JobRepository

from .conftest import VIDEO_URL, FakeDownloader, wait_for

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def fast_hashing(monkeypatch):
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**10)


class World:
    """One running app; one TestClient (own cookie jar) per signed-in user."""

    def __init__(self, settings, downloader):
        from main import create_app

        self.app = create_app(settings, downloader)
        self.root = TestClient(self.app)
        self.root.__enter__()  # runs the lifespan once
        r = self.root.post("/api/auth/setup", json={"username": "root", "password": PASSWORD})
        assert r.status_code == 201, r.text
        self.clients = {"root": self.root}

    @property
    def manager(self) -> DownloadManager:
        return self.app.state.manager

    def user(self, name: str, *, is_admin: bool = False) -> TestClient:
        r = self.root.post("/api/users", json={"username": name, "password": PASSWORD, "is_admin": is_admin})
        assert r.status_code == 201, r.text
        client = TestClient(self.app)  # shares app.state, no second lifespan
        r = client.post("/api/auth/login", json={"username": name, "password": PASSWORD})
        assert r.status_code == 200, r.text
        self.clients[name] = client
        return client

    def close(self):
        self.root.__exit__(None, None, None)


@pytest.fixture
def world(auth_settings):
    w = World(auth_settings, FakeDownloader())
    yield w
    w.close()


def _download(client) -> str:
    r = client.post("/api/downloads", json={"url": VIDEO_URL})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _wait_done(world, job_id):
    wait_for(lambda: world.manager.get_job(job_id).status is JobStatus.COMPLETED)


def _ids(client, **params) -> set[str]:
    r = client.get("/api/downloads", params=params)
    assert r.status_code == 200, r.text
    return {j["id"] for j in r.json()["downloads"]}


# --------------------------------------------------------------------------- #
# Non-admins
# --------------------------------------------------------------------------- #
def test_users_only_list_their_own_downloads(world):
    alice, bob = world.user("alice"), world.user("bob")
    a, b = _download(alice), _download(bob)
    r = _download(world.root)
    assert _ids(alice) == {a}
    assert _ids(bob) == {b}
    assert _ids(world.root) == {r}  # admins see only their own by default
    body = alice.get("/api/downloads").json()
    assert body["total"] == 1 and body["downloads"][0].get("owner") is None


def test_other_users_jobs_are_404_everywhere(world):
    alice, bob = world.user("alice"), world.user("bob")
    b = _download(bob)
    _wait_done(world, b)
    assert bob.get(f"/api/downloads/{b}/file").status_code == 200  # sanity
    for method, path in [
        ("GET", f"/api/downloads/{b}"),
        ("GET", f"/api/downloads/{b}/events"),
        ("GET", f"/api/downloads/{b}/file"),
        ("HEAD", f"/api/downloads/{b}/file"),
        ("GET", f"/api/downloads/{b}/stream"),
        ("DELETE", f"/api/downloads/{b}"),
    ]:
        resp = alice.request(method, path)
        assert resp.status_code == 404, (method, path, resp.status_code)
        if method != "HEAD":
            # Same answer as for a job that never existed: nothing is revealed.
            assert resp.json() == {"detail": f"Download {b!r} not found"}
    assert bob.get(f"/api/downloads/{b}").status_code == 200  # untouched
    assert world.manager.get_job(b).status is JobStatus.COMPLETED


def test_other_users_active_job_cannot_be_cancelled(world):
    gate = threading.Event()
    world.manager.downloader.gate = gate
    alice, bob = world.user("alice"), world.user("bob")
    b = _download(bob)
    assert alice.delete(f"/api/downloads/{b}").status_code == 404
    assert world.manager.get_job(b).status.is_active
    gate.set()


def test_non_admin_all_true_is_forbidden(world):
    alice = world.user("alice")
    _download(alice)
    r = alice.get("/api/downloads", params={"all": "true"})
    assert r.status_code == 403
    assert alice.get("/api/downloads", params={"all": "false"}).status_code == 200


def test_demoted_admin_loses_all_view(world):
    boss = world.user("boss", is_admin=True)
    assert boss.get("/api/downloads", params={"all": "true"}).status_code == 200
    uid = {u["username"]: u["id"] for u in world.root.get("/api/users").json()["users"]}["boss"]
    assert world.root.patch(f"/api/users/{uid}", json={"is_admin": False}).status_code == 200
    assert boss.get("/api/downloads", params={"all": "true"}).status_code == 403


def test_unauthenticated_requests_are_rejected(world):
    anon = TestClient(world.app)
    assert anon.get("/api/downloads").status_code == 401
    assert anon.post("/api/downloads", json={"url": VIDEO_URL}).status_code == 401


def test_health_has_only_aggregate_counts(world):
    alice, bob = world.user("alice"), world.user("bob")
    b = _download(bob)
    body = alice.get("/api/health").json()
    assert b not in str(body)
    assert "downloads" not in body


# --------------------------------------------------------------------------- #
# Admins
# --------------------------------------------------------------------------- #
def test_admin_all_true_lists_everyone_with_owner(world):
    alice, bob = world.user("alice"), world.user("bob")
    a, b = _download(alice), _download(bob)
    r = _download(world.root)
    body = world.root.get("/api/downloads", params={"all": "true"}).json()
    owners = {j["id"]: j["owner"] for j in body["downloads"]}
    assert owners == {a: "alice", b: "bob", r: "root"}
    assert body["total"] == 3


def test_admin_can_read_any_job_by_id(world):
    alice = world.user("alice")
    a = _download(alice)
    _wait_done(world, a)
    assert world.root.get(f"/api/downloads/{a}").json()["owner"] == "alice"
    assert world.root.get(f"/api/downloads/{a}/file").status_code == 200
    assert world.root.get(f"/api/downloads/{a}/stream").status_code == 200


def test_admin_deletes_other_users_finished_video(world, caplog):
    alice = world.user("alice")
    a = _download(alice)
    _wait_done(world, a)
    job_dir = world.manager.download_dir / a
    assert job_dir.is_dir()
    with caplog.at_level(logging.INFO, logger="services.download_manager"):
        r = world.root.delete(f"/api/downloads/{a}")
    assert r.status_code == 200 and r.json()["action"] == "deleted"
    assert not job_dir.exists()
    assert _ids(alice) == set()
    rec = [x for x in caplog.records if getattr(x, "event", None) == "job_deleted_by_admin"]
    assert rec and rec[0].actor == "root" and rec[0].owner == "alice" and rec[0].job_id == a


def test_admin_deletes_other_users_active_video(world):
    gate = threading.Event()
    world.manager.downloader.gate = gate
    alice = world.user("alice")
    a = _download(alice)
    wait_for(lambda: world.manager.get_job(a).status is JobStatus.DOWNLOADING)
    assert world.manager.active_counts_by_owner()
    r = world.root.delete(f"/api/downloads/{a}")
    assert r.status_code == 200 and r.json()["action"] == "deleted"
    assert _ids(alice) == set()
    assert alice.get(f"/api/downloads/{a}").status_code == 404
    assert world.manager.active_counts_by_owner() == {}  # the owner's slot is free
    wait_for(lambda: not (world.manager.temp_dir / a).exists())
    assert not (world.manager.download_dir / a).exists()


def test_admin_deleting_own_active_job_only_cancels(world):
    gate = threading.Event()
    world.manager.downloader.gate = gate
    r = _download(world.root)
    resp = world.root.delete(f"/api/downloads/{r}")
    assert resp.json()["action"] == "cancelled"
    gate.set()


def test_owner_sse_ends_when_admin_deletes(world):
    gate = threading.Event()
    world.manager.downloader.gate = gate
    alice = world.user("alice")
    a = _download(alice)
    wait_for(lambda: world.manager.get_job(a).status is JobStatus.DOWNLOADING)
    done = threading.Event()
    chunks: list[str] = []

    def listen():
        with alice.stream("GET", f"/api/downloads/{a}/events") as resp:
            assert resp.status_code == 200
            for line in resp.iter_lines():
                chunks.append(line)
        done.set()

    t = threading.Thread(target=listen, daemon=True)
    t.start()
    wait_for(lambda: any(line.startswith("event: job") for line in chunks))
    assert world.root.delete(f"/api/downloads/{a}").status_code == 200
    assert done.wait(5), "the owner's event stream did not end"
    text = "\n".join(chunks)
    assert "event: deleted" in text or '"status":"cancelled"' in text


# --------------------------------------------------------------------------- #
# Persistence and migration
# --------------------------------------------------------------------------- #
def test_owner_survives_restart(auth_settings):
    w = World(auth_settings, FakeDownloader())
    alice = w.user("alice")
    a = _download(alice)
    _wait_done(w, a)
    w.close()

    from main import create_app

    app = create_app(auth_settings, FakeDownloader())
    with TestClient(app) as client:
        r = client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
        assert r.status_code == 200
        assert _ids(client) == {a}
        root = TestClient(app)
        root.post("/api/auth/login", json={"username": "root", "password": PASSWORD})
        assert _ids(root) == set()
        assert app.state.manager.get_job(a).owner is None  # internal snapshot


def test_v1_database_upgrades_and_jobs_go_to_first_admin(auth_settings):
    db = auth_settings.db_path
    db.parent.mkdir(parents=True, exist_ok=True)
    # A Phase 3 (schema v1) jobs table without user_id.
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY, url TEXT NOT NULL, status TEXT NOT NULL, title TEXT, thumbnail TEXT,
            duration INTEGER, filename TEXT, file_path TEXT, file_size INTEGER, created_at TEXT NOT NULL,
            started_at TEXT, completed_at TEXT, progress REAL NOT NULL DEFAULT 0,
            downloaded_bytes INTEGER, total_bytes INTEGER, error TEXT
        );
        PRAGMA user_version=1;
        """
    )
    old_id = "a" * 32
    conn.execute(
        "INSERT INTO jobs (id, url, status, created_at, progress) VALUES (?, ?, 'failed', ?, 0)",
        (old_id, VIDEO_URL, "2026-01-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()

    w = World(auth_settings, FakeDownloader())  # setup creates the first admin
    try:
        alice = w.user("alice")
        assert _ids(w.root) == {old_id}
        assert _ids(alice) == set()
        assert alice.get(f"/api/downloads/{old_id}").status_code == 404
    finally:
        w.close()
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert "user_id" in cols
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute("SELECT user_id FROM jobs WHERE id = ?", (old_id,)).fetchone()[0] == 1
    assert any(r[1] == "jobs_user_id" for r in conn.execute("PRAGMA index_list(jobs)"))
    conn.close()


def test_existing_admin_adopts_unowned_jobs_at_startup(auth_settings):
    w = World(auth_settings, FakeDownloader())
    w.close()
    repo = JobRepository(auth_settings.db_path, auth_settings.download_dir)
    repo.open()
    orphan = DownloadJob(id="b" * 32, url=VIDEO_URL, status=JobStatus.FAILED)
    repo.save(orphan)
    repo.close()

    from main import create_app

    app = create_app(auth_settings, FakeDownloader())
    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "root", "password": PASSWORD})
        assert _ids(client) == {orphan.id}


def test_repository_migration_is_idempotent(tmp_path):
    repo = JobRepository(tmp_path / "db.sqlite", tmp_path / "dl")
    repo.open()
    repo.save(DownloadJob(id="c" * 32, url=VIDEO_URL, user_id=7))
    repo.close()
    repo.open()
    assert repo.get("c" * 32).user_id == 7
    assert repo.assign_unowned(1) == 0
    repo.close()


# --------------------------------------------------------------------------- #
# Manager-level checks (the single enforcement point)
# --------------------------------------------------------------------------- #
def test_manager_enforces_ownership(settings, fake_downloader):
    mgr = DownloadManager(settings, fake_downloader)
    try:
        alice, bob = Actor(1, username="alice"), Actor(2, username="bob")
        admin = Actor(3, is_admin=True, username="root")
        job = mgr.create_job(VIDEO_URL, alice)
        for call in (
            lambda: mgr.get_job(job.id, bob),
            lambda: mgr.get_file(job.id, bob),
            lambda: mgr.get_stream(job.id, bob),
            lambda: mgr.cancel_job(job.id, bob),
            lambda: mgr.delete_job(job.id, bob),
            lambda: mgr.subscribe(job.id, lambda: None, bob),
        ):
            with pytest.raises(JobNotFoundError):
                call()
        assert [j.id for j in mgr.list_jobs(alice)] == [job.id]
        assert mgr.list_jobs(bob) == []
        assert mgr.list_jobs(admin) == []
        assert [j.id for j in mgr.list_jobs(admin, all_users=True)] == [job.id]
        with pytest.raises(NotAllowedError):
            mgr.list_jobs(bob, all_users=True)
        assert mgr.get_job(job.id, admin).id == job.id
    finally:
        mgr.shutdown(wait=True)


# --------------------------------------------------------------------------- #
# Single-user mode (AUTH_ENABLED=false)
# --------------------------------------------------------------------------- #
def test_auth_disabled_sees_and_controls_every_job(settings):
    repo = JobRepository(settings.db_path, settings.download_dir)
    repo.open()
    owned = DownloadJob(id="d" * 32, url=VIDEO_URL, status=JobStatus.FAILED, user_id=5)
    repo.save(owned)
    repo.close()

    from main import create_app

    with TestClient(create_app(settings, FakeDownloader())) as client:
        new = _download(client)
        assert _ids(client) == {owned.id, new}
        assert _ids(client, all="true") == {owned.id, new}
        assert client.get(f"/api/downloads/{owned.id}").json()["owner"] is None
        assert client.delete(f"/api/downloads/{owned.id}").status_code == 200
        manager = client.app.state.manager
        assert manager._jobs[new].user_id is None  # no account: owner stays NULL
