"""Entry point: python -m stockbot [--dry-run | --demo]"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

STATIC = Path(__file__).resolve().parents[2] / "web-ui" / "dist"


def _dry_run() -> int:
    from stockbot.config import Settings
    from stockbot.db import init_db, make_engine, make_session_factory
    from stockbot.health import Health
    from stockbot.market_calendar import KST
    from stockbot.scheduler import plan_jobs
    from stockbot.settings_store import load_runtime

    settings = Settings()
    engine = make_engine(settings.db_url)
    init_db(engine)
    sf = make_session_factory(engine)
    with sf() as s:
        cfg = load_runtime(s)
    today = datetime.now(KST).date()
    for d in (today, today + timedelta(days=1)):
        jobs = plan_jobs(d, cfg)
        print(f"{d} (KST): " + (", ".join(f"{j.name} {j.run_at:%H:%M} [{j.session_date}]" for j in jobs) or "작업 없음"))
    print("health:", Health(sf).status() or "기록 없음")
    print("mode:", cfg.mode.model_dump())
    return 0


def _state_cli(a) -> int:
    import json
    from datetime import timezone

    from stockbot.state_file import export_state, import_state

    now = datetime.now(timezone.utc)
    if a.export_demo:
        from stockbot.demo import build_demo

        deps, _ = build_demo()
        data = {**export_state(deps, now), "label": "데모 — 가짜 데이터"}
        Path(a.export_demo).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        print(f"데모 학습 파일 저장: {a.export_demo}")
        return 0
    from stockbot.app_factory import build_deps
    from stockbot.config import Settings

    deps = build_deps(Settings())
    if a.import_file:
        counts = import_state(deps, json.loads(Path(a.import_file).read_text(encoding="utf-8")))
        print("불러옴:", ", ".join(f"{k} {v}건" for k, v in counts.items()))
    if a.export:
        Path(a.export).write_text(json.dumps(export_state(deps, now, include_cache=a.with_cache), ensure_ascii=False),
                                  encoding="utf-8")
        print(f"학습 파일 저장: {a.export}")
    return 0


def _drive_auth() -> int:
    """One-time, on the owner's PC: Google login in the browser → print the refresh token for Render."""
    import secrets
    import threading
    import webbrowser
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlparse

    from pydantic_settings import BaseSettings, SettingsConfigDict

    from stockbot.backup.drive import auth_url, exchange_code

    class _G(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="STOCKBOT_", env_file=".env", extra="ignore")
        gdrive_client_id: str | None = None
        gdrive_client_secret: str | None = None

    g = _G()
    cid = g.gdrive_client_id or input("OAuth 클라이언트 ID: ").strip()
    secret = g.gdrive_client_secret or input("OAuth 클라이언트 보안 비밀번호: ").strip()
    state = secrets.token_urlsafe(16)
    got: dict[str, str] = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = parse_qs(urlparse(self.path).query)
            ok = q.get("state", [""])[0] == state and "code" in q
            if ok:
                got["code"] = q["code"][0]
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(("완료. 이 창을 닫고 터미널로 돌아가세요." if ok else "잘못된 요청입니다.").encode("utf-8"))

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    redirect = f"http://127.0.0.1:{srv.server_port}"
    url = auth_url(cid, redirect, state)
    print("브라우저에서 구글 로그인 후 '허용'을 누르세요. 창이 안 열리면 이 주소를 여세요:\n" + url)
    webbrowser.open(url)
    t = threading.Thread(target=lambda: [srv.handle_request() for _ in range(5) if "code" not in got], daemon=True)
    t.start()
    t.join(timeout=300)
    srv.server_close()
    if "code" not in got:
        print("시간 안에 승인되지 않았습니다. 다시 실행하세요.")
        return 1
    token = exchange_code(cid, secret, got["code"], redirect)
    print("\n성공. Render 환경변수에 아래 세 값을 넣으세요 (이 토큰은 비밀번호처럼 다루세요):")
    print(f"STOCKBOT_GDRIVE_CLIENT_ID={cid}")
    print("STOCKBOT_GDRIVE_CLIENT_SECRET=(위에서 쓴 보안 비밀번호)")
    print(f"STOCKBOT_GDRIVE_REFRESH_TOKEN={token}")
    return 0


def _kis_deps():
    from stockbot.app_factory import build_deps
    from stockbot.config import Settings

    return build_deps(Settings())


def _kis_cli(a) -> int:
    """--kis-check / --kis-roundtrip TICKER, against --kis-env mock (default) or live. A live round trip goes
    through the bot's own SwitchingBroker and live gate; when the gate is closed it prints why and exits 1."""
    import time
    from datetime import timezone

    from stockbot.broker.ops import kis_check, roundtrip

    deps = _kis_deps()

    def now_fn():
        return datetime.now(timezone.utc)

    if a.kis_check:
        ok, lines = kis_check(deps, a.kis_env, now_fn())
        print("\n".join(lines))
        return 0 if ok else 1
    try:
        lines = roundtrip(deps, a.kis_roundtrip, a.kis_env, now_fn, time.sleep)
    finally:
        release = getattr(deps.broker, "release_lease", None)
        if callable(release):  # the running bot (if any) can take over live trading at once
            release()
    print("\n".join(lines))
    return 0 if lines.ok else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="stockbot")
    p.add_argument("--dry-run", action="store_true", help="오늘·내일 스케줄과 상태만 출력")
    p.add_argument("--demo", action="store_true", help="가짜 데이터로 관리페이지만 실행 (비밀번호 demo)")
    p.add_argument("--export", metavar="FILE", help="학습 파일 내보내기 (현재 DB → JSON)")
    p.add_argument("--with-cache", action="store_true", help="내보낼 때 LLM 응답 캐시도 포함")
    p.add_argument("--import", dest="import_file", metavar="FILE", help="학습 파일 불러오기 (JSON → 현재 DB)")
    p.add_argument("--export-demo", metavar="FILE", help="가짜 데이터로 만든 학습 파일 (정적 사이트 기본 화면용)")
    p.add_argument("--drive-auth", action="store_true", help="구글 드라이브 백업용 refresh token 발급 (PC에서 한 번)")
    p.add_argument("--backup-now", action="store_true", help="지금 바로 백업 (설정된 드라이브/텔레그램으로)")
    p.add_argument("--kis-check", action="store_true", help="KIS 연결 점검 (읽기 전용: 토큰·잔고·현금·시세)")
    p.add_argument("--kis-roundtrip", metavar="TICKER",
                   help="KIS 1주 왕복 테스트: 매수 → 체결 확인 → 체결된 수량만 매도 (미국 장중에만)")
    p.add_argument("--kis-env", choices=["mock", "live"], default="mock",
                   help="--kis-check / --kis-roundtrip 대상: mock(모의투자, 기본) 또는 live(실계좌, 실전 잠금 그대로 적용)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    a = p.parse_args(argv)
    from stockbot.secrets_filter import install_log_filter, register_settings_secrets

    install_log_filter()
    register_settings_secrets()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if a.dry_run:
        return _dry_run()
    if a.drive_auth:
        return _drive_auth()
    if a.backup_now:
        from datetime import timezone

        from stockbot.app_factory import build_deps
        from stockbot.config import Settings

        res = build_deps(Settings()).backup.run(datetime.now(timezone.utc), "수동")
        print("백업 완료:" if res.ok else "백업 실패:", res.name or res.error)
        return 0 if res.ok else 1
    if a.kis_check or a.kis_roundtrip:
        return _kis_cli(a)
    if a.export or a.import_file or a.export_demo:
        return _state_cli(a)

    import uvicorn

    from stockbot.web.app import create_app

    if a.demo:
        from stockbot.demo import build_demo

        deps, settings = build_demo()
        uvicorn.run(create_app(deps, settings, static_dir=STATIC), host=a.host, port=a.port)
        return 0

    from stockbot.app_factory import build_deps
    from stockbot.config import Settings
    from stockbot.pipeline.daily import DailyCycle
    from stockbot.pipeline.news_watch import NewsWatcher
    from stockbot.scheduler import start_scheduler
    from stockbot.telegram.bot import KVOffsetStore, TelegramPoller, register_commands
    from stockbot.telegram.commands import CommandService

    settings = Settings()
    deps = build_deps(settings)
    sched = start_scheduler(deps, DailyCycle(deps), NewsWatcher(deps))
    poller = None
    if settings.telegram_token and settings.telegram_chat_ids:
        poller = TelegramPoller(settings.telegram_token, CommandService(deps, settings),
                                offset_store=KVOffsetStore(deps.session_factory))
        poller.start()
        register_commands(settings.telegram_token)
        deps.notifier.send("🤖 주식 봇이 시작됐습니다. /help 로 명령어를 볼 수 있어요.")
    try:
        uvicorn.run(create_app(deps, settings, static_dir=STATIC), host=a.host, port=a.port)
    finally:
        sched.shutdown(wait=False)
        if poller:
            poller.stop()
        release = getattr(deps.broker, "release_lease", None)
        if callable(release):  # graceful stop: the next start can take over live trading at once
            release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
