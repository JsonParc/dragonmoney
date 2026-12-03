import gzip
import json
import sqlite3
from datetime import timedelta

import httpx
import pytest
from pipe_fakes import NOW, make_deps

from stockbot.backup.drive import DriveClient, auth_url
from stockbot.backup.service import BackupService
from stockbot.backup.snapshot import make_snapshot
from stockbot.models import LLMCall, NewsRow, ScoreEvent

NAIVE = NOW.replace(tzinfo=None)


class FakeDrive:
    def __init__(self, fail=False):
        self.files: list[dict] = []
        self.fail = fail
        self.n = 0

    def ensure_folder(self, name):
        return "folder1"

    def upload(self, path, name, folder_id, mime="application/gzip"):
        if self.fail:
            raise httpx.ConnectError("drive down")
        self.n += 1
        f = {"id": f"f{self.n}", "name": name, "size": path.stat().st_size, "body": path.read_bytes()}
        self.files.append(f)
        return f

    def list(self, folder_id, prefix):
        return [f for f in self.files if f["name"].startswith(prefix)]

    def delete(self, file_id):
        self.files = [f for f in self.files if f["id"] != file_id]


class FakeDocs:
    def __init__(self):
        self.sent = []

    def send_document(self, path, caption):
        self.sent.append((path.name, caption, path.stat().st_size))


@pytest.fixture
def deps():
    d = make_deps()
    with d.session_factory() as s:
        s.add(ScoreEvent(seat_id="chart_trend", debate_id=1, delta=1.0, reason="individual", created_at=NAIVE))
        s.add(LLMCall(cache_key="old", provider="p", model="m", input_tokens=1, output_tokens=1, cost_usd=0,
                      response_text="x" * 100, created_at=NAIVE - timedelta(days=40)))
        s.add(LLMCall(cache_key="new", provider="p", model="m", input_tokens=1, output_tokens=1, cost_usd=0,
                      response_text="y", created_at=NAIVE - timedelta(days=1)))
        for k, age in enumerate((400, 200, 3)):
            s.add(NewsRow(url=f"https://n/{k}", title=f"t{k}", title_norm=f"t{k}",
                          published_at=NAIVE - timedelta(days=age), fetched_at=NAIVE - timedelta(days=age)))
        s.commit()
    return d


def _open_snapshot(raw: bytes, tmp_path):
    db = tmp_path / "restored.db"
    db.write_bytes(gzip.decompress(raw))
    return sqlite3.connect(db)


def _count(con, table):
    return con.execute(f"select count(*) from {table}").fetchone()[0]


def test_snapshot_is_gzipped_sqlite_without_llm_cache(deps, tmp_path):
    path = make_snapshot(deps.session_factory, tmp_path, NOW)
    assert path.name.startswith("snapshot-") and path.name.endswith(".db.gz")
    con = _open_snapshot(path.read_bytes(), tmp_path)
    assert _count(con, "score_events") == 1 and _count(con, "llm_calls") == 0 and _count(con, "news_items") == 3
    con.close()


def test_backup_uploads_to_drive_and_keeps_last_n(deps, tmp_path):
    drive = FakeDrive()
    svc = BackupService(deps, drive=drive, work_dir=tmp_path, keep=2)
    for k in range(3):
        assert svc.run(NOW + timedelta(days=k)).ok
    names = [f["name"] for f in drive.list("folder1", "snapshot-")]
    assert len(names) == 2
    assert "드라이브" in svc.status_text() and "성공" in svc.status_text()
    assert not list(tmp_path.glob("*.gz"))  # local temp files cleaned up


def test_weekly_also_backs_up_the_card_bot_without_touching_main_retention(deps, tmp_path):
    from stockbot.cardbot import build_card_bot, ensure_started
    from stockbot.db import init_db, make_engine, make_session_factory

    e = make_engine("sqlite://")
    init_db(e)
    deps.card = build_card_bot(deps, session_factory=make_session_factory(e), now_fn=lambda: NOW)
    ensure_started(deps.card, NOW)
    drive = FakeDrive()
    svc = BackupService(deps, drive=drive, work_dir=tmp_path, keep=1)
    for k in range(2):
        svc.weekly(NOW + timedelta(days=7 * k))
    names = [f["name"] for f in drive.files]
    assert len([n for n in names if n.startswith("snapshot-")]) == 1
    card = [n for n in names if n.startswith("cardbot-")]
    assert len(card) == 2 and all("snapshot" not in n for n in card)


def test_backup_falls_back_to_telegram_document(deps, tmp_path):
    docs = FakeDocs()
    res = BackupService(deps, drive=None, docs=docs, work_dir=tmp_path).run(NOW)
    assert res.ok and res.where == "telegram" and docs.sent[0][0].startswith("snapshot-")


def test_backup_failure_is_recorded_and_alerted(deps, tmp_path):
    svc = BackupService(deps, drive=FakeDrive(fail=True), work_dir=tmp_path)
    res = svc.run(NOW)
    assert not res.ok and "drive down" in res.error
    assert any("백업 실패" in m.text for m in deps.notifier.messages)
    assert "실패" in svc.status_text()


def test_without_any_destination_backup_reports_not_configured(deps, tmp_path):
    res = BackupService(deps, drive=None, docs=None, work_dir=tmp_path).run(NOW)
    assert not res.ok and "설정" in res.error


def test_maintenance_prunes_old_llm_cache_only_when_enabled(deps, tmp_path):
    BackupService(deps, drive=FakeDrive(), work_dir=tmp_path).maintenance(NOW)
    with deps.session_factory() as s:
        assert s.query(LLMCall).count() == 2  # default: never prune (the PC keeps its backtest cache)
    BackupService(deps, drive=FakeDrive(), work_dir=tmp_path, prune_llm_days=30).maintenance(NOW)
    with deps.session_factory() as s:
        assert [c.cache_key for c in s.query(LLMCall)] == ["new"]


def test_old_news_archived_then_deleted_when_db_is_big(deps, tmp_path):
    drive = FakeDrive()
    svc = BackupService(deps, drive=drive, work_dir=tmp_path, max_db_bytes=1, news_keep_days=180,
                        forget_news_days=None)  # C51 forgetting off: the archive path on its own
    svc.maintenance(NOW)
    archives = drive.list("folder1", "archive-news-")
    assert len(archives) == 1
    rows = [json.loads(x) for x in gzip.decompress(archives[0]["body"]).decode("utf-8").splitlines()]
    assert sorted(r["title"] for r in rows if r["_table"] == "news_items") == ["t0", "t1"]
    with deps.session_factory() as s:
        assert [n.title for n in s.query(NewsRow)] == ["t2"]


def test_old_news_kept_if_archive_upload_fails(deps, tmp_path):
    svc = BackupService(deps, drive=FakeDrive(fail=True), work_dir=tmp_path, max_db_bytes=1, news_keep_days=180,
                        forget_news_days=None)
    svc.maintenance(NOW)
    with deps.session_factory() as s:
        assert s.query(NewsRow).count() == 3


def test_small_db_keeps_news(deps, tmp_path):
    drive = FakeDrive()
    BackupService(deps, drive=drive, work_dir=tmp_path, max_db_bytes=10**12).maintenance(NOW)
    assert not drive.list("folder1", "archive-news-")


# ---------------------------------------------------------------- Drive REST client
def _drive_transport(log):
    def handler(req: httpx.Request) -> httpx.Response:
        log.append(req)
        url = str(req.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            return httpx.Response(200, json={"access_token": "AT", "expires_in": 3600})
        if req.method == "GET" and "/drive/v3/files" in url:
            return httpx.Response(200, json={"files": []})
        if req.method == "POST" and "uploadType=resumable" in url:
            return httpx.Response(200, headers={"Location": "https://upload.example/session1"})
        if req.method == "POST" and url.startswith("https://www.googleapis.com/drive/v3/files"):
            return httpx.Response(200, json={"id": "folderX"})
        if req.method == "PUT":
            rng = req.headers["Content-Range"]
            end, total = int(rng.split("-")[1].split("/")[0]), int(rng.split("/")[1])
            if end + 1 < total:
                return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})
            return httpx.Response(200, json={"id": "file1", "name": "x"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_drive_client_resumable_upload_in_chunks(tmp_path):
    log = []
    f = tmp_path / "a.gz"
    f.write_bytes(b"z" * (600 * 1024))
    c = DriveClient("cid", "secret", "refresh", client=httpx.Client(transport=_drive_transport(log)),
                    chunk_size=256 * 1024)
    assert c.ensure_folder("dragonmoney-backups") == "folderX"
    assert c.upload(f, "a.gz", "folderX")["id"] == "file1"
    puts = [r for r in log if r.method == "PUT"]
    assert [r.headers["Content-Range"] for r in puts] == ["bytes 0-262143/614400", "bytes 262144-524287/614400",
                                                         "bytes 524288-614399/614400"]
    assert sum(1 for r in log if "oauth2" in str(r.url)) == 1  # token refreshed once and reused
    assert all(r.headers["Authorization"] == "Bearer AT" for r in log if "oauth2" not in str(r.url))


def test_drive_auth_url_requests_least_privilege():
    u = auth_url("cid", "http://127.0.0.1:8765")
    assert "scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive.file" in u and "access_type=offline" in u


def test_weekly_sends_summary_with_backup_line(deps, tmp_path):
    BackupService(deps, drive=FakeDrive(), work_dir=tmp_path).weekly(NOW)
    msg = deps.notifier.messages[-1].text
    assert "주간 요약" in msg and "백업 완료" in msg and "구글 드라이브" in msg
