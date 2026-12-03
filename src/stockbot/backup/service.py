"""Backup + housekeeping policy.

- run(): snapshot the DB (minus caches) → Google Drive folder, keeping the last `keep` snapshots.
  Without Drive, falls back to sending the file to Telegram (if small enough).
- maintenance(): optionally prune the old LLM response cache (server only — the PC keeps it for cheap
  backtest re-runs), and when the DB grows past `max_db_bytes`, archive old news to Drive first and only
  delete it after the upload succeeded. Debates / opinions / grades are never pruned.
"""
from __future__ import annotations

import gzip
import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, select

from stockbot.backup.snapshot import engine_of, make_snapshot
from stockbot.market_calendar import KST
from stockbot.models import LLMCall, NewsClusterRow, NewsRow
from stockbot.secrets_filter import redact
from stockbot.settings_store import get_kv, set_kv

log = logging.getLogger(__name__)
FOLDER = "dragonmoney-backups"
TELEGRAM_MAX_BYTES = 45 * 1024 * 1024  # Telegram bots may upload up to 50 MB
STATUS_KEY = "backup_status"


@dataclass
class BackupResult:
    ok: bool
    where: str = ""
    name: str = ""
    size: int = 0
    error: str = ""


def _naive(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None) if dt.tzinfo is None else dt.astimezone(tz=None).replace(tzinfo=None)


def _mb(n: int | float) -> str:
    return f"{n / 1024 / 1024:,.1f}MB"


class BackupService:
    def __init__(self, deps, drive=None, docs=None, work_dir: Path = Path("data/backup_tmp"), keep: int = 8,
                 prune_llm_days: int | None = None, max_db_bytes: int = 800 * 1024 * 1024, news_keep_days: int = 180,
                 forget_news_days: int | None = 7):
        self.d = deps
        self.forget_news_days = forget_news_days  # C51: None keeps raw news (then only the big-DB archive applies)
        self.drive = drive
        self.docs = docs
        self.work_dir = Path(work_dir)
        self.keep = keep
        self.prune_llm_days = prune_llm_days
        self.max_db_bytes = max_db_bytes
        self.news_keep_days = news_keep_days

    # ------------------------------------------------------------------ upload
    def _send(self, path: Path, caption: str) -> str:
        if self.drive is not None:
            folder = self.drive.ensure_folder(FOLDER)
            self.drive.upload(path, path.name, folder)
            return "drive"
        if self.docs is not None:
            if path.stat().st_size > TELEGRAM_MAX_BYTES:
                raise RuntimeError(f"파일이 {_mb(path.stat().st_size)}라 텔레그램으로 보낼 수 없습니다. 구글 드라이브를 설정하세요.")
            self.docs.send_document(path, caption)
            return "telegram"
        raise RuntimeError("백업 대상이 설정되지 않았습니다 (구글 드라이브 또는 텔레그램).")

    def run(self, now: datetime, reason: str = "정기") -> BackupResult:
        path = None
        try:
            path = make_snapshot(self.d.session_factory, self.work_dir, now)
            size = path.stat().st_size
            where = self._send(path, f"🗄 DB 백업 ({reason}) {path.name} · {_mb(size)}")
            if where == "drive":
                self._retain()
            res = BackupResult(True, where=where, name=path.name, size=size)
        except Exception as e:  # noqa: BLE001 — report every failure instead of crashing the job
            res = BackupResult(False, error=str(e) or type(e).__name__)
            self.d.notifier.send(f"⚠️ 백업 실패: {res.error}")
        finally:
            if path is not None and path.exists():
                path.unlink()
        self._save_status(res, now)
        return res

    def _retain(self) -> None:
        folder = self.drive.ensure_folder(FOLDER)
        snaps = sorted(self.drive.list(folder, "snapshot-"), key=lambda f: f["name"])  # names carry the timestamp
        for f in snaps[:-self.keep] if len(snaps) > self.keep else []:
            self.drive.delete(f["id"])

    # ------------------------------------------------------------- housekeeping
    def db_bytes(self) -> int:
        with engine_of(self.d.session_factory).connect() as c:
            pc = c.exec_driver_sql("PRAGMA page_count").scalar() or 0
            ps = c.exec_driver_sql("PRAGMA page_size").scalar() or 0
        return int(pc * ps)

    def _vacuum(self) -> None:
        with engine_of(self.d.session_factory).connect().execution_options(isolation_level="AUTOCOMMIT") as c:
            c.exec_driver_sql("VACUUM")

    def maintenance(self, now: datetime) -> dict:
        out = {"llm_pruned": 0, "news_archived": 0, "news_forgotten": 0}
        if self.prune_llm_days:
            cutoff = _naive(now) - timedelta(days=self.prune_llm_days)
            with self.d.session_factory() as s:
                out["llm_pruned"] = s.execute(delete(LLMCall).where(LLMCall.created_at < cutoff)).rowcount or 0
                s.commit()
        if self.forget_news_days:  # C51: raw news forgotten (important ones stay as memos); never blocks the rest
            try:
                from stockbot.data.news_memory import forget_old_news
                out["news_forgotten"] = forget_old_news(self.d, now, self.forget_news_days)["items"]
            except Exception as e:  # noqa: BLE001
                log.error(redact(f"forgetting old news failed: {type(e).__name__}: {e}"))
        if self.db_bytes() > self.max_db_bytes:
            out["news_archived"] = self._archive_news(now)
        if out["llm_pruned"] or out["news_archived"] or out["news_forgotten"]:
            self._vacuum()
        return out

    def _archive_news(self, now: datetime) -> int:
        from stockbot.state_file import _dump_row

        cutoff = _naive(now) - timedelta(days=self.news_keep_days)
        with self.d.session_factory() as s:
            items = s.execute(select(NewsRow).where(NewsRow.published_at < cutoff)).scalars().all()
            clusters = s.execute(select(NewsClusterRow).where(NewsClusterRow.last_seen < cutoff)).scalars().all()
            if not items and not clusters:
                return 0
            self.work_dir.mkdir(parents=True, exist_ok=True)
            path = self.work_dir / f"archive-news-{now.astimezone(KST):%Y%m%d-%H%M%S}.jsonl.gz"
            with gzip.open(path, "wt", encoding="utf-8") as f:
                for table, rows in (("news_items", items), ("news_clusters", clusters)):
                    for r in rows:
                        f.write(json.dumps({"_table": table, **_dump_row(r)}, ensure_ascii=False) + "\n")
            item_ids, cluster_ids = [r.id for r in items], [r.id for r in clusters]
        try:
            self._send(path, f"🗄 오래된 뉴스 보관 ({len(item_ids)}건)")
        except Exception as e:  # noqa: BLE001 — never delete what was not archived
            self.d.notifier.send(f"⚠️ 오래된 뉴스 보관 실패, 서버에서 지우지 않았습니다: {e}")
            return 0
        finally:
            path.unlink(missing_ok=True)
        with self.d.session_factory() as s:
            if item_ids:
                s.execute(delete(NewsRow).where(NewsRow.id.in_(item_ids)))
            if cluster_ids:
                s.execute(delete(NewsClusterRow).where(NewsClusterRow.id.in_(cluster_ids)))
            s.commit()
        return len(item_ids) + len(cluster_ids)

    # ---------------------------------------------------------------- schedule
    def weekly(self, now: datetime) -> BackupResult:
        """Sunday job: housekeeping, backup, and a performance summary to Telegram."""
        from stockbot.report.perf import perf_text

        m = self.maintenance(now)
        res = self.run(now, "주간")
        extra = []
        card = getattr(self.d, "card", None)
        if card is not None:  # C53: the card bot's own DB, its own file name (outside the main retention)
            path = None
            try:
                path = make_snapshot(card.session_factory, self.work_dir, now, prefix="cardbot")
                self._send(path, f"🗄 카드 봇 DB 백업 {path.name} · {_mb(path.stat().st_size)}")
            except Exception as e:  # noqa: BLE001 - never blocks the main backup
                extra.append(f"카드 봇 백업 실패: {redact(str(e) or type(e).__name__)}")
            finally:
                if path is not None and path.exists():
                    path.unlink()
        if m["news_archived"]:
            extra.append(f"오래된 뉴스 {m['news_archived']}건 보관 후 정리")
        line = (f"🗄 백업 완료 ({'구글 드라이브' if res.where == 'drive' else '텔레그램'}, {_mb(res.size)})"
                if res.ok else "🗄 백업 실패 — /backupstatus 확인")
        self.d.notifier.send("\n".join(["📅 주간 요약", perf_text(self.d), line, *extra]))
        return res

    # ------------------------------------------------------------------ status
    def _save_status(self, res: BackupResult, now: datetime) -> None:
        with self.d.session_factory() as s:
            st = get_kv(s, STATUS_KEY, {}) or {}
            st["last_attempt"] = {**asdict(res), "at": now.isoformat()}
            if res.ok:
                st["last_ok"] = st["last_attempt"]
            set_kv(s, STATUS_KEY, st)
            s.commit()

    def status_text(self) -> str:
        with self.d.session_factory() as s:
            st = get_kv(s, STATUS_KEY, {}) or {}
        where = {"drive": "구글 드라이브", "telegram": "텔레그램"}
        dest = "구글 드라이브" if self.drive is not None else "텔레그램 (드라이브 미설정)" if self.docs else "없음 — 설정 필요"
        lines = [f"백업 대상: {dest}", f"DB 크기: {_mb(self.db_bytes())} (정리 기준 {_mb(self.max_db_bytes)})"]
        ok, last = st.get("last_ok"), st.get("last_attempt")
        lines.append(f"마지막 성공: {ok['at'][:16]} · {where.get(ok['where'], ok['where'])} · {_mb(ok['size'])}"
                     if ok else "마지막 성공: 없음")
        if last and not last.get("ok"):
            lines.append(f"최근 시도 실패: {last['at'][:16]} — {last.get('error')}")
        return "\n".join(lines)
