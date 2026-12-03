"""Telegram command handling as plain functions (no Telegram library). Shared with the web API."""
from __future__ import annotations

import hmac
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from stockbot.config import trading_halted
from stockbot.market_calendar import KST, is_market_open, is_trading_day, trading_session
from stockbot.models import DebateRow, OrderRow
from stockbot.pipeline.context import PriceMarket, next_open_after, portfolio_view
from stockbot.risk.rules import OrderIntent

PIN_TTL = timedelta(seconds=120)
LIQ_TTL = timedelta(seconds=120)

HELP = """명령어
/status 상태  /report 오늘 보고서  /positions 보유  /pending 승인 대기
/auto on|off 자동 모드 (on은 PIN)  /pause 신규 매수만 일시정지  /resume 재개 (PIN)
/stop 긴급 정지 (토론·AI·매수·일반 매도 멈춤, 강제 손절은 계속)
/mode paper|real 브로커 전환 (PIN)  /budget 금액 투입금 한도 (PIN)  /liquidate 전량 매도 (PIN)
/kischeck KIS 연결 점검  /orders 처리 안 된 KIS 주문
/resolve 번호 cancelled | filled 수량 가격  앱에서 확인한 주문 정리 (PIN)
/resetloss 실전 하루 손실 기준 초기화 (PIN)  /resetpeak 고점 대비 손실 기준 초기화 (PIN)
/cost AI 비용 (원화 한도·잠금)  /costlock AI 비용 잠금  /costunlock manual|restart|recovery (PIN)
/costlimit daily|monthly|call|total 금액 (PIN)  /paidseat 좌석 on|off (PIN)  /freeverify gemini|groq 근거|off (PIN)
/redebate 지난 장 토론이 모두 비었을 때 다음 장 전에 다시 토론 (PIN)  /cards [토론번호] 카드 기록 보기
/perf 수익률 요약·그래프  /perf 1m|3m|6m|12m|전체  /perf 2026-12-01~2027-03-31 (직접 지정)
/urgent 긴급 토론 후보·하루 3칸·사후 채점 (진짜 긴급했는지)
/card 카드 봇 (기존 봇과 비교)  /cardpos 카드 봇 보유  /carddebates [번호] 카드 토론  /cardgraph 번호 그래프
/explain 번호 카드 토론 자연어 설명  /cardreset 카드 봇을 기존 봇 지금 상태에서 다시 시작 (PIN)
/ask 질문 (또는 그냥 질문을 보내세요)
/backup 지금 백업  /backupstatus 백업 상태  /unlockweb 웹 로그인 잠금 해제 (PIN)  /logoutall 모든 웹 로그인 끊기 (PIN)
/weblogin 웹 관리페이지 일회용 로그인 링크 (PIN, 5분)"""


CARD_COMMANDS = ("/card", "/cardpos", "/carddebates", "/cardgraph", "/explain", "/cardreset")

BOT_COMMANDS: list[tuple[str, str]] = [
    ("status", "봇 상태와 자산"),
    ("report", "오늘 투자 설명회 보고서"),
    ("positions", "보유 종목"),
    ("pending", "승인 대기 주문"),
    ("auto", "자동 모드 on/off (on은 PIN)"),
    ("pause", "신규 매수만 일시정지"),
    ("stop", "긴급 정지 (손절만 계속)"),
    ("resume", "재개 (PIN)"),
    ("budget", "투입금 한도 변경 (PIN)"),
    ("mode", "모의/실전 전환 (PIN)"),
    ("liquidate", "전량 매도 (PIN)"),
    ("kischeck", "KIS 연결 점검"),
    ("orders", "처리 안 된 KIS 주문"),
    ("resolve", "앱에서 확인한 주문 정리 (PIN)"),
    ("resetloss", "실전 하루 손실 기준 초기화 (PIN)"),
    ("resetpeak", "고점 대비 손실 기준 초기화 (PIN)"),
    ("cost", "AI 비용 (원화 한도·잠금)"),
    ("costlock", "AI 비용 잠금 (유료 AI·신규 매수 중지)"),
    ("costunlock", "AI 비용 잠금 해제 (PIN)"),
    ("costlimit", "AI 비용 한도 변경 (PIN)"),
    ("paidseat", "좌석별 유료 AI 대체 허용 (PIN)"),
    ("freeverify", "무료 AI 키 확인 등록 (PIN)"),
    ("redebate", "빈 토론 다시 하기 (PIN)"),
    ("cards", "토론 카드 기록 보기"),
    ("perf", "수익률·그래프 (1m 3m 6m 12m 전체 날짜~날짜)"),
    ("urgent", "긴급 토론 후보·채점"),
    ("card", "카드 봇 요약 (기존 봇과 비교)"),
    ("cardpos", "카드 봇 보유 종목"),
    ("carddebates", "카드 토론 목록·보기"),
    ("cardgraph", "카드 토론 그래프"),
    ("explain", "카드 토론 자연어 설명"),
    ("cardreset", "카드 봇 다시 시작 (PIN)"),
    ("backup", "지금 백업"),
    ("backupstatus", "백업 상태"),
    ("unlockweb", "웹 로그인 잠금 해제 (PIN)"),
    ("logoutall", "모든 웹 로그인 끊기 (PIN)"),
    ("weblogin", "웹 일회용 로그인 링크 (PIN)"),
    ("ask", "봇에게 질문"),
    ("id", "이 채팅의 ID 확인"),
    ("help", "명령어 목록"),
]


@dataclass
class Reply:
    text: str
    buttons: list[tuple[str, str]] | None = None
    photo: bytes | None = None   # a PNG sent before the text (C48: /perf chart)


# ------------------------------------------------------------- shared actions (web + telegram)
def check_pin(settings, pin: str | None) -> bool:
    return pin is not None and hmac.compare_digest(str(pin).strip().encode("utf-8"), str(settings.pin).encode("utf-8"))


PIN_MAX_FAILS = 5
PIN_LOCK = timedelta(minutes=5)       # first lock; each lock in a row doubles
PIN_LOCK_MAX = timedelta(hours=1)


class PinGuard:
    """Shared PIN attempt limiter for web + Telegram. Locks escalate and alert the owner."""

    def __init__(self, on_lock=None):
        self.fails = 0
        self.streak = 0
        self.locked_until: datetime | None = None
        self.on_lock = on_lock

    def check(self, settings, pin: str | None, now: datetime) -> str:
        if self.locked_until and now < self.locked_until:
            return "locked"
        if check_pin(settings, pin):
            self.fails, self.streak = 0, 0
            return "ok"
        self.fails += 1
        if self.fails >= PIN_MAX_FAILS:
            lock = min(PIN_LOCK_MAX, PIN_LOCK * 2 ** min(self.streak, 16))
            self.fails, self.locked_until = 0, now + lock
            self.streak += 1
            if self.on_lock:
                try:
                    self.on_lock(lock)
                except Exception:  # noqa: BLE001
                    pass
        return "wrong"


def pin_guard(deps) -> PinGuard:
    g = getattr(deps, "_pin_guard", None)
    if g is None:
        def alert(lock: timedelta) -> None:
            deps.notifier.send(f"🔐 PIN이 5번 틀려 {int(lock.total_seconds() // 60)}분 잠갔습니다. "
                               "본인이 아니라면 웹 비밀번호와 텔레그램 계정을 확인하세요.")

        g = PinGuard(on_lock=alert)
        deps._pin_guard = g
    return g


def set_automation(deps, value: str) -> None:
    cfg = deps.runtime()
    cfg.mode.automation = value
    deps.save_runtime(cfg)


def set_paused(deps, paused: bool, reason: str | None = None, code: str | None = None) -> None:
    """True: add a pause reason (default: the user's) next to any other. False: clear every reason."""
    from stockbot.pause import USER, add_pause, clear_pauses, update_runtime
    if paused:
        add_pause(deps, code or USER, reason or "사용자 일시정지")
    else:
        update_runtime(deps, clear_pauses)


STOP_REPLY = ("⛔ 긴급 정지: 토론·AI 호출·매수·일반 매도를 멈췄습니다. 강제 손절은 계속 동작합니다. "
              "재개: /resume (PIN)  ·  전량 매도: /liquidate (PIN)")


def set_halted(deps, reason: str = "사용자 긴급 정지") -> None:
    """/stop (no PIN, it only reduces activity): the persisted emergency halt. Also pauses buys (an existing
    pause reason is kept), so every buy check that knows only 'paused' refuses too. Cleared only by
    resume_trading (/resume, PIN)."""
    from stockbot.halt_latch import engage
    from stockbot.pause import HALT, _apply, pause_reasons, update_runtime
    engage(deps.session_factory)

    def fn(cfg):
        cfg.mode.halted, cfg.mode.halt_reason = True, reason
        r = pause_reasons(cfg.mode)
        r.setdefault(HALT, reason)
        _apply(cfg.mode, r)
    update_runtime(deps, fn)


def set_budget(deps, amount: float) -> None:
    cfg = deps.runtime()
    cfg.budget_usd = amount
    deps.save_runtime(cfg)


def live_mode_problems(deps, now: datetime) -> list[str]:
    """What is missing before /mode real may switch (spec 5.3). Empty = allowed."""
    from stockbot.broker.live_gate import check_record_problem
    from stockbot.risk.hard_limits import HardLimits

    out = []
    if getattr(deps, "real_broker", None) is None:
        out.append("실전 브로커가 아직 설정되지 않았습니다 (KIS 실전 키·시크릿·계좌 환경변수 필요)")
    if getattr(deps.settings, "live_trading_enabled", False) is not True:
        out.append("STOCKBOT_LIVE_TRADING_ENABLED 꺼짐 (Render 환경변수에서 켜야 함)")
    check = check_record_problem(deps.session_factory, now)
    if check:
        out.append(f"24시간 안의 실전 연결 테스트 통과 기록 필요 — {check}")
    missing = HardLimits.from_settings(deps.settings).missing()
    if missing:
        out.append("하드 리밋 환경변수 미설정: " + ", ".join(missing))
    return out


def set_broker_mode(deps, value: str, now: datetime | None = None) -> tuple[bool, str]:
    """Switch paper/real. /mode paper is never refused (it is the emergency cut).

    Order matters (no window where a stale sync or an old switch time could let an order out):
    live_since is written first, then the live gate is closed (unsynced), and only then the mode saved.
    Switching to real then syncs the account."""
    now = now or datetime.now(timezone.utc)
    if value not in ("paper", "real"):
        return False, "사용법: /mode paper 또는 /mode real"
    if value == "real":
        problems = live_mode_problems(deps, now)
        if problems:
            return False, "실전으로 전환할 수 없습니다:\n" + "\n".join(f"- {p}" for p in problems)
    from stockbot.settings_store import get_kv, set_kv

    cfg = deps.runtime()
    with deps.session_factory() as s:
        no_since = get_kv(s, "live_since") is None
    changed = cfg.mode.broker != value
    # the switch time moves only when turning real on (or when it was never recorded): asking again while
    # already real must not invalidate orders staged since
    switching_on = value == "real" and (changed or no_since)
    if switching_on:
        with deps.session_factory() as s:  # orders made before this moment are never sent live
            set_kv(s, "live_since", now.isoformat())
            s.commit()
    gate = getattr(deps, "live_gate", None)
    if (changed or switching_on) and gate is not None:
        gate.mark_unsynced()  # a sync from an earlier real period never counts again
    cfg.mode.broker = value
    deps.save_runtime(cfg)
    if value == "paper":
        return True, "브로커를 모의로 전환했습니다." + _live_left_behind(deps)
    if not switching_on:
        return True, "브로커를 실전으로 전환했습니다."
    msg = "브로커를 실전으로 전환했습니다. 이전에 만든 주문은 실전으로 보내지 않습니다."
    sync = getattr(deps.broker, "sync", None)
    if callable(sync):
        msg += (" 계좌 동기화 완료." if sync(now) else
                " 계좌 동기화 실패 — 동기화될 때까지 실전 주문을 하지 않습니다.")
    return True, msg


def _live_left_behind(deps) -> str:
    """What stays in the live account after /mode paper (the bot stops managing it)."""
    summary = getattr(deps.broker, "live_summary", None)
    if not callable(summary):
        return ""
    try:
        holdings, open_orders = summary()
    except Exception:  # noqa: BLE001 - the switch already happened; say we could not list
        return "\n⚠️ 실계좌 보유 목록을 읽지 못했습니다. 실계좌 보유 종목은 이제 봇이 관리하지 않습니다 (손절 포함)."
    lines = []
    if holdings:
        lines.append("⚠️ 실계좌 보유 종목은 이제 봇이 관리하지 않습니다 (손절 포함): "
                     + ", ".join(f"{t} × {q}주" for t, q in holdings.items()))
    if open_orders:
        lines.append(f"남은 실전 주문 {open_orders}건은 결과(체결·취소)만 계속 확인하고 새 실전 주문은 내지 않습니다.")
    return ("\n" + "\n".join(lines)) if lines else ""


def resume_trading(deps) -> list[str]:
    """/resume (PIN) from Telegram or the web: clear the pause AND the /stop halt, and acknowledge the foreign
    live holdings/orders found by the latest sync (at their current quantities). Returns what was acknowledged."""
    from stockbot.broker.switching import acknowledge_unknown, clear_transient_block

    from stockbot.halt_latch import resume
    from stockbot.pause import clear_pauses, update_runtime

    def clear():
        def fn(cfg):
            clear_pauses(cfg)
            cfg.mode.halted, cfg.mode.halt_reason = False, None
        update_runtime(deps, fn)
    resume(deps.session_factory, clear)
    clear_transient_block(deps)
    return acknowledge_unknown(deps)


def decide_approval(deps, approval_id: int, approve: bool, now: datetime) -> str:
    q = deps.approvals
    return q.approve(approval_id, now) if approve else q.reject(approval_id, now)


def last_session(now: datetime) -> date:
    d = now.astimezone(KST).date()
    for k in range(10):
        day = d - timedelta(days=k)
        if is_trading_day(day) and trading_session(day).close_kst <= now:
            return day
    return d


def liquidate(deps, now: datetime) -> str:
    intents = [OrderIntent(ticker=t, side="sell", qty=p.qty, kind="sell", reason="사용자 전량 매도",
                           idempotency_key=f"liquidate:{t}:{now.isoformat()}")
               for t, p in deps.broker.positions().items()]
    if not intents:
        return "보유 종목이 없습니다."
    if is_market_open(now):
        res = deps.executor.execute_now(intents, now)
        return "전량 매도 실행: " + ", ".join(f"{r.ticker} {r.status}" for r in res)
    cfg = deps.runtime()
    deps.executor.stage(intents, cfg.mode, cfg.rebuy_auto, next_open_after(now))
    return f"장이 닫혀 있어 다음 장 시작 때 {len(intents)}종목 전량 매도합니다."


def _stop_state(m) -> str:
    if trading_halted(m):
        return (f" · ⛔ 긴급 정지 ({m.halt_reason or '사용자'}) — 토론·AI·매수·일반 매도 멈춤, 강제 손절만 동작")
    if m.paused:
        return f" · ⏸ 매수 일시정지 ({m.pause_reason or '사용자'}) — 매도·토론은 계속"
    return ""


def _cost_line(deps, now: datetime) -> str:
    from stockbot.llm.budget import won
    try:
        b = deps.budget
        cfg, sums, locks = b.config(), b.spend_krw(now), b.locks(now)
    except Exception as e:  # noqa: BLE001 - /status never fails on the cost part
        return f"AI 비용: 읽기 실패 ({type(e).__name__}) — 신규 매수·유료 AI 차단"
    line = (f"AI 비용 오늘 {won(sums['day'])} / {won(cfg.daily_cap_krw)} · 이번 달 {won(sums['month'])} / "
            f"{won(cfg.monthly_cap_krw)}")
    return line + (" · 🔒 비용 잠금 (" + ", ".join(locks) + ") — /cost" if locks else "")


def status_text(deps, now: datetime) -> str:
    from stockbot.broker.ops import kis_status_lines

    cfg = deps.runtime()
    pf = portfolio_view(deps, PriceMarket(deps.prices, last_session(now)))
    m = cfg.mode
    lines = [f"모드: {'실전' if m.broker == 'real' else '모의'} · {'자동' if m.automation == 'auto' else '반자동'}"
             + _stop_state(m),
             f"총자산 ${pf.equity:,.2f} (현금 ${pf.cash:,.2f}, 보유 {len(pf.positions)}종목)",
             f"투입금 한도 ${cfg.budget_usd:,.0f}",
             "허용 상품: " + (", ".join(n for n, on in (("ETF", cfg.active_rules().allow_etf),
                                                    ("레버리지·인버스", cfg.active_rules().allow_leveraged_etf),
                                                    ("저거래량", cfg.active_rules().allow_low_volume)) if on)
                            or "개별 주식만"),
             f"승인 대기 {len(deps.approvals.pending(now))}건",
             _cost_line(deps, now)]
    failing = deps.health.failing()
    lines.append("상태: " + ("정상" if not failing else "장애 — " + ", ".join(failing)))
    lines += kis_status_lines(deps, now)
    return "\n".join(lines)


def positions_text(deps, now: datetime) -> str:
    from stockbot.broker.mock_view import kis_mock_lines

    pf = portfolio_view(deps, PriceMarket(deps.prices, last_session(now)))
    real = deps.runtime().mode.broker == "real"
    lines = [f"[{'실계좌 (봇 몫)' if real else '봇 모의 장부'}] 총 ${pf.equity:,.2f} (현금 ${pf.cash:,.2f})"]
    if not pf.positions:
        lines.append("보유 종목이 없습니다.")
    lines += [f"{p.ticker}: {p.qty}주 평단 ${p.avg_price:,.2f} 현재 ${p.last_price:,.2f} ({p.pnl_pct:+.1%})"
              for p in pf.positions.values()]
    return "\n".join(lines + [""] + kis_mock_lines(deps))  # C50: the 한투 모의투자 account, read only


def debate_text(deps, debate_id: int) -> str:
    with deps.session_factory() as s:
        r = s.get(DebateRow, debate_id)
        if r is None:
            return "토론 기록이 없습니다."
        res = r.result_json or {}
    lines = [f"토론 #{r.id} {r.ticker} ({r.as_of}) — 결론: {r.direction or ('교착' if r.deadlock else '없음')}"]
    for rnd in res.get("rounds", []):
        for o in rnd:
            lines.append(f"[R{o['round']}] {o['seat_id']}: {o['action']} ({o['confidence']:.2f}) {o['rationale'][:120]}")
    if r.referee_summary:
        lines.append(f"심판: {r.referee_summary}")
    return "\n".join(lines)


def cards_text(deps, debate_id: int) -> str:
    """C47 '카드 기록 보기': every round's cards per seat (evidence, own risks, rebuttals) with the Korean meaning,
    and which cards the debate leaned on most."""
    from collections import Counter

    from stockbot.debate.cards import CARDS

    with deps.session_factory() as s:
        r = s.get(DebateRow, debate_id)
        if r is None:
            return "토론 기록이 없습니다."
        res = r.result_json or {}

    def ko(code: str) -> str:
        return f"{code}({CARDS[code]})" if code in CARDS else code

    lines = [f"🃏 카드 기록 — 토론 #{r.id} {r.ticker} ({r.as_of})"]
    used: Counter = Counter()
    for rnd in res.get("rounds", []):
        if not rnd:
            continue
        lines.append(f"\n[라운드 {rnd[0]['round']}]")
        for o in rnd:
            if not o.get("valid", True):
                why = {"provider": "AI 사용량 한도·장애 (감점 없음)", "format": "답 형식 오류"}.get(o.get("fail"), "응답 실패")
                lines.append(f"- {o['seat_id']}: 기권 — {why}")
                continue
            cards, risks, counters = o.get("cards") or [], o.get("risks") or [], o.get("counters") or []
            used.update(cards)
            parts = [f"근거 {', '.join(ko(c) for c in cards)}" if cards else "근거 카드 없음"]
            if risks:
                parts.append(f"위험 {', '.join(ko(c) for c in risks)}")
            for c in counters:
                parts.append(f"반박 {c.get('target')}의 {c.get('card')} → {ko(str(c.get('counter')))}")
            lines.append(f"- {o['seat_id']} {o['action']}: " + " / ".join(parts))
    if used:
        lines.append("\n가장 많이 쓴 근거: " + ", ".join(f"{ko(c)} {n}회" for c, n in used.most_common(5)))
    else:
        lines.append("\n이 토론에는 근거 카드가 없습니다.")
    return "\n".join(lines)


def debate_reply(deps, debate_id: int) -> "Reply":
    """The debate text with a '카드 기록 보기' button (C47)."""
    return Reply(debate_text(deps, debate_id), buttons=[("🃏 카드 기록 보기", f"cards:{debate_id}")])


class CommandService:
    def __init__(self, deps, settings):
        self.d = deps
        self.settings = settings
        self._pin_wait: dict[int, tuple[str, str, datetime]] = {}
        self._liq_ok: dict[int, datetime] = {}

    def _allowed(self, chat_id: int) -> bool:
        return chat_id in set(self.settings.telegram_chat_ids)

    def latch_stop(self, chat_id: int) -> None:
        if self._allowed(chat_id):
            from stockbot.halt_latch import engage
            engage(self.d.session_factory)

    # ------------------------------------------------------------- text
    def handle_text(self, chat_id: int, text: str, now: datetime) -> Reply | None:
        text = (text or "").strip()
        if text.split("@")[0].lower() == "/id":  # lets the owner find the chat id to put in STOCKBOT_TELEGRAM_CHAT_IDS
            return Reply(f"이 채팅의 ID: {chat_id}")
        if not self._allowed(chat_id):
            return None
        wait = self._pin_wait.pop(chat_id, None)
        if wait and now - wait[2] <= PIN_TTL and not text.startswith("/"):
            res = pin_guard(self.d).check(self.settings, text, now)
            if res == "locked":
                return Reply("PIN을 여러 번 틀려 5분간 잠겼습니다.")
            if res != "ok":
                return Reply("PIN이 틀렸습니다. 요청을 취소했습니다.")
            return self._run_protected(chat_id, wait[0], wait[1], now)
        if not text.startswith("/") and (re.fullmatch(r"\d{4,8}", text) or check_pin(self.settings, text)):
            return Reply("지금 PIN을 기다리는 요청이 없습니다. 명령을 먼저 보내주세요.")
        if not text.startswith("/"):
            return self._ask(text, now)
        cmd, _, arg = text.partition(" ")
        cmd, arg = cmd.lower().split("@")[0], arg.strip()
        if cmd in ("/start", "/help"):
            return Reply(HELP)
        if cmd == "/status":
            return Reply(status_text(self.d, now))
        if cmd == "/positions":
            return Reply(positions_text(self.d, now))
        if cmd == "/pending":
            return self._pending(now)
        if cmd == "/report":
            from stockbot.report.daily_report import collect_report_data, render_report

            return Reply(render_report(collect_report_data(self.d, last_session(now), now), None))
        if cmd == "/cost":
            from stockbot.llm.cost_ops import cost_text

            return Reply(cost_text(self.d, now))
        if cmd == "/costlock":  # no PIN: it only reduces spending
            from stockbot.llm.cost_ops import cost_lock

            return Reply(cost_lock(self.d, now))
        if cmd == "/costunlock":
            from stockbot.llm.cost_ops import UNLOCK_USAGE, parse_unlock

            fx = self.d.budget.config().krw_per_usd
            return (self._ask_pin(chat_id, "costunlock", arg, now) if parse_unlock(arg, fx)
                    else Reply(UNLOCK_USAGE))
        if cmd == "/costlimit":
            from stockbot.llm.cost_ops import LIMIT_USAGE, parse_costlimit

            return self._ask_pin(chat_id, "costlimit", arg, now) if parse_costlimit(arg) else Reply(LIMIT_USAGE)
        if cmd == "/paidseat":
            from stockbot.llm.cost_ops import PAID_USAGE, _seats, parse_paidseat

            return (self._ask_pin(chat_id, "paidseat", arg, now) if parse_paidseat(arg)
                    else Reply(PAID_USAGE + ", ".join(_seats())))
        if cmd == "/freeverify":
            from stockbot.llm.cost_ops import FREE_USAGE, parse_freeverify

            return self._ask_pin(chat_id, "freeverify", arg, now) if parse_freeverify(arg) else Reply(FREE_USAGE)
        if cmd == "/auto":
            if arg == "off":
                set_automation(self.d, "semi")
                return Reply("자동 모드를 껐습니다. 신규 매수는 승인을 받습니다.")
            if arg == "on":
                return self._ask_pin(chat_id, "auto_on", "", now)
            return Reply("사용법: /auto on 또는 /auto off")
        if cmd == "/pause":
            set_paused(self.d, True, "사용자 일시정지")
            return Reply("⏸ 신규 매수를 일시정지했습니다. 매도(손절·토론 결정)와 토론은 계속됩니다. "
                         "전부 멈추려면 /stop, 재개는 /resume (PIN)")
        if cmd == "/stop":
            set_halted(self.d, "사용자 긴급 정지")
            return Reply(STOP_REPLY)
        if cmd == "/kischeck":  # read-only (no order): no PIN, like /status
            from stockbot.broker.ops import kischeck_text

            return Reply(kischeck_text(self.d, now))
        if cmd == "/orders":
            from stockbot.broker.ops import unresolved_orders_text

            return Reply(unresolved_orders_text(self.d, now))
        if cmd == "/resolve":
            from stockbot.broker.ops import RESOLVE_USAGE, check_resolvable, parse_resolve_args

            parsed = parse_resolve_args(arg)
            if parsed is None:
                return Reply(RESOLVE_USAGE)
            problem = check_resolvable(self.d, parsed[0])
            if problem:
                return Reply(problem)
            return self._ask_pin(chat_id, "resolve", arg, now)
        if cmd == "/resetloss":
            return self._ask_pin(chat_id, "resetloss", "", now)
        if cmd == "/resetpeak":
            return self._ask_pin(chat_id, "resetpeak", "", now)
        if cmd == "/redebate":  # C45: says why not before asking the PIN
            from stockbot.pipeline.redebate import redebate_check

            session, ids, problem = redebate_check(self.d, now)
            if problem:
                return Reply(problem)
            return self._ask_pin(chat_id, "redebate", "", now)
        if cmd == "/resume":
            return self._ask_pin(chat_id, "resume", "", now)
        if cmd == "/mode" and arg in ("paper", "real"):
            return self._ask_pin(chat_id, "mode", arg, now)
        if cmd == "/budget":
            try:
                amount = float(arg.replace(",", "").replace("$", ""))
                if amount <= 0:
                    raise ValueError
            except ValueError:
                return Reply("사용법: /budget 5000")
            return self._ask_pin(chat_id, "budget", str(amount), now)
        if cmd == "/liquidate":
            return self._ask_pin(chat_id, "liquidate", "", now)
        if cmd == "/cards":  # C47: 카드 기록 보기
            if arg.lstrip("#").isdigit():
                return Reply(cards_text(self.d, int(arg.lstrip("#"))))
            with self.d.session_factory() as s:
                rows = s.execute(select(DebateRow).order_by(DebateRow.id.desc()).limit(9)).scalars().all()
            if not rows:
                return Reply("아직 토론이 없습니다.")
            return Reply("카드 기록을 볼 토론을 고르세요 (또는 /cards 토론번호):",
                         buttons=[(f"#{r.id} {r.ticker}", f"cards:{r.id}") for r in rows])
        if cmd in CARD_COMMANDS:  # C53 card bot
            return self._card(chat_id, cmd, arg.lstrip("#"), now)
        if cmd == "/urgent":  # C54: emergency triage (slots, candidates, verdicts, tag weights)
            from stockbot.pipeline.urgency import summary_text

            return Reply(summary_text(self.d, now))
        if cmd == "/perf":  # C48: /perf [1m|3m|6m|12m|전체|날짜~날짜] with a chart image
            from stockbot.report.perf import perf_reply

            text, png = perf_reply(self.d, arg, now.astimezone(KST).date())
            return Reply(text, photo=png)
        if cmd in ("/backup", "/backupstatus"):
            b = getattr(self.d, "backup", None)
            if b is None:
                return Reply("백업 기능이 설정되지 않았습니다.")
            if cmd == "/backupstatus":
                return Reply(b.status_text())
            res = b.run(now, "수동")
            return Reply(f"백업 완료: {res.name} ({res.size / 1024 / 1024:.1f}MB, "
                         f"{'구글 드라이브' if res.where == 'drive' else '텔레그램'})" if res.ok else f"백업 실패: {res.error}")
        if cmd == "/unlockweb":
            return self._ask_pin(chat_id, "unlockweb", "", now)
        if cmd == "/weblogin":
            return self._ask_pin(chat_id, "weblogin", "", now)
        if cmd == "/logoutall":
            return self._ask_pin(chat_id, "logoutall", "", now)
        if cmd == "/ask":
            return self._ask(arg, now) if arg else Reply("사용법: /ask 질문")
        return Reply("알 수 없는 명령입니다.\n" + HELP)

    def _card(self, chat_id: int, cmd: str, arg: str, now: datetime) -> Reply:
        from stockbot import cardbot_view as v

        card = getattr(self.d, "card", None)
        if card is None:
            return Reply(v.OFF)
        if cmd == "/card":
            return Reply(v.summary_text(self.d, card, now))
        if cmd == "/cardpos":
            return Reply(v.positions_text(card, now))
        if cmd == "/cardreset":
            return self._ask_pin(chat_id, "cardreset", "", now)
        if cmd == "/carddebates" and not arg:
            rows = v.debates(self.d, card, limit=9)
            if not rows:
                return Reply("아직 카드 토론이 없습니다.")
            return Reply("볼 카드 토론을 고르세요 (또는 /carddebates 번호):",
                         buttons=[(f"#{r['id']} {r['ticker']} {r['as_of'][5:]}", f"carddebate:{r['id']}") for r in rows])
        if not arg.isdigit():
            return Reply(f"사용법: {cmd} 토론번호")
        return self._card_view({"/carddebates": "carddebate", "/cardgraph": "cardgraph",
                                "/explain": "explain"}[cmd], int(arg), now)

    def _card_view(self, kind: str, did: int, now: datetime) -> Reply:
        from stockbot import cardbot_view as v

        card = getattr(self.d, "card", None)
        if card is None:
            return Reply(v.OFF)
        if kind == "cardgraph":
            return Reply(v.graph_text(self.d, card, did))
        if kind == "explain":
            return Reply(v.explain(self.d, card, did, now))
        text = v.debate_text(self.d, card, did)
        if text == v.NO_DEBATE:
            return Reply(text)
        return Reply(text, buttons=[("🕸 그래프", f"cardgraph:{did}"), ("🗣 자연어로 설명", f"explain:{did}")])

    def _ask_pin(self, chat_id: int, action: str, arg: str, now: datetime) -> Reply:
        self._pin_wait[chat_id] = (action, arg, now)
        return Reply("PIN을 입력하세요 (2분 안에).")

    def _run_protected(self, chat_id: int, action: str, arg: str, now: datetime) -> Reply:
        if action == "auto_on":
            set_automation(self.d, "auto")
            return Reply("자동 모드를 켰습니다. 정해둔 한도 안에서 승인 없이 매수합니다.")
        if action == "resume":
            acked = resume_trading(self.d)
            extra = (f"\n실계좌의 봇이 모르는 보유/주문({', '.join(acked)})은 확인한 것으로 보고 건드리지 않습니다."
                     if acked else "")
            return Reply("재개했습니다." + extra)
        if action == "mode":
            return Reply(set_broker_mode(self.d, arg, now)[1])
        if action == "budget":
            set_budget(self.d, float(arg))
            return Reply(f"투입금 한도를 ${float(arg):,.0f}로 바꿨습니다.")
        if action == "unlockweb":
            auth = getattr(self.d, "web_auth", None)
            if auth is None:
                return Reply("웹 관리페이지가 실행 중이 아닙니다.")
            auth.unlock()
            return Reply("웹 로그인 잠금을 풀었습니다.")
        if action == "weblogin":  # C46: works even while someone keeps the password login locked
            import os

            auth = getattr(self.d, "web_auth", None)
            if auth is None:
                return Reply("웹 관리페이지가 실행 중이 아닙니다.")
            token = auth.issue_link(self.d.session_factory)
            base = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/") or "(관리페이지 주소)"
            return Reply(f"🔑 일회용 로그인 링크 (5분, 한 번만, 새로 받으면 이전 링크는 무효):\n{base}/login-link?t={token}\n"
                         "링크를 열고 '로그인'을 누르세요. 다 쓴 뒤 이 메시지는 지워도 됩니다.")
        if action == "logoutall":
            from stockbot.web.auth import bump_session_version

            bump_session_version(self.d.session_factory)
            return Reply("모든 웹 로그인을 끊었습니다. 다시 로그인해야 합니다. 비밀번호가 새었다면 STOCKBOT_WEB_PASSWORD도 바꾸세요.")
        if action == "cardreset":
            from stockbot.cardbot import reset_card_bot

            card = getattr(self.d, "card", None)
            return Reply(reset_card_bot(card, now) if card is not None else "카드 봇이 꺼져 있습니다.")
        if action == "liquidate":
            self._liq_ok[chat_id] = now
            return Reply("정말 전량 매도할까요?", buttons=[("예", "liquidate:yes"), ("아니오", "liquidate:no")])
        if action == "resolve":  # only the bot's records change: nothing is sent to KIS
            from stockbot.broker.ops import RESOLVE_USAGE, parse_resolve_args, resolve_order

            parsed = parse_resolve_args(arg)
            if parsed is None:
                return Reply(RESOLVE_USAGE)
            oid, act, qty, price = parsed
            return Reply(resolve_order(self.d, oid, act, now, qty=qty, price=price)[1])
        if action == "resetloss":
            from stockbot.broker.ops import reset_loss

            return Reply(reset_loss(self.d, now))
        if action in ("costunlock", "costlimit", "paidseat", "freeverify"):
            from stockbot.llm import cost_ops as co

            if action == "costunlock":
                return Reply(co.cost_unlock(self.d, co.parse_unlock(arg, self.d.budget.config().krw_per_usd),
                                            now))
            if action == "costlimit":
                return Reply(co.set_cost_limit(self.d, *co.parse_costlimit(arg)))
            if action == "paidseat":
                return Reply(co.set_paid_seat(self.d, *co.parse_paidseat(arg)))
            return Reply(co.set_free_verified(self.d, *co.parse_freeverify(arg), now))
        if action == "resetpeak":
            from stockbot.broker.ops import reset_peak

            return Reply(reset_peak(self.d, now))
        if action == "redebate":
            from stockbot.pipeline.redebate import redebate, redebate_check

            session, ids, problem = redebate_check(self.d, now)
            if problem:
                return Reply(problem)

            def job():  # minutes of AI calls: off the Telegram loop, so /stop etc. keep working meanwhile
                try:
                    text = redebate(self.d, now)   # started right away: 'now' is the time it was asked
                except Exception as e:  # noqa: BLE001
                    from stockbot.secrets_filter import redact
                    text = redact(f"⚠️ 다시 토론 실패: {type(e).__name__}: {e}")
                self.d.notifier.send(text)
            self._spawn(job)
            return Reply(f"🔁 {session} 장을 다시 토론합니다 (빈 토론 {len(ids)}건 정리). 몇 분 걸리며, 끝나면 결과를 보냅니다.")
        return Reply("알 수 없는 요청입니다.")

    @staticmethod
    def _spawn(fn) -> None:
        import threading

        threading.Thread(target=fn, name="redebate", daemon=True).start()

    def _pending(self, now: datetime) -> Reply:
        rows = self.d.approvals.pending(now)
        if not rows:
            return Reply("승인 대기 중인 주문이 없습니다.")
        lines, buttons = [], []
        for a in rows:
            lines.append(f"#{a.id} {a.ticker} {a.qty}주 {a.kind} — {a.reason}")
            buttons += [(f"승인 #{a.id}", f"approve:{a.id}"), (f"거절 #{a.id}", f"reject:{a.id}")]
        return Reply("\n".join(lines), buttons=buttons)

    def _ask(self, question: str, now: datetime) -> Reply:
        from stockbot.report.qa import answer_question, build_qa_context

        if trading_halted(self.d.runtime()):  # /stop: no LLM calls at all
            return Reply("⛔ 긴급 정지 중이라 AI 질문에 답하지 않습니다. 재개: /resume (PIN)")
        try:
            ctx = build_qa_context(self.d, last_session(now), now)
        except Exception:
            ctx = ""
        return Reply(answer_question(self.d.router, question, ctx, now))

    # ------------------------------------------------------------- buttons
    def handle_callback(self, chat_id: int, data: str, now: datetime) -> Reply | None:
        if not self._allowed(chat_id):
            return None
        kind, _, arg = (data or "").partition(":")
        if kind in ("approve", "reject") and arg.isdigit():
            res = decide_approval(self.d, int(arg), kind == "approve", now)
            return Reply({"ok": "승인했습니다" if kind == "approve" else "거절했습니다",
                          "already": "이미 처리된 건입니다", "expired": "만료된 건입니다"}[res])
        if kind == "detail" and arg.isdigit():
            with self.d.session_factory() as s:
                o = s.get(OrderRow, int(arg))
                if o is None:
                    return Reply("주문 기록이 없습니다.")
                from stockbot.models import DecisionRow

                dec = s.get(DecisionRow, o.decision_id) if o.decision_id else None
            return debate_reply(self.d, dec.debate_id) if dec else Reply(f"{o.ticker} {o.qty}주 {o.kind}: {o.reason}")
        if kind == "debate" and arg.isdigit():
            return debate_reply(self.d, int(arg))
        if kind == "cards" and arg.isdigit():
            return Reply(cards_text(self.d, int(arg)))
        if kind in ("carddebate", "cardgraph", "explain") and arg.isdigit():  # C53
            return self._card_view(kind, int(arg), now)
        if kind == "liquidate":
            ok_at = self._liq_ok.pop(chat_id, None)
            if arg != "yes":
                return Reply("전량 매도를 취소했습니다.")
            if ok_at is None or now - ok_at > LIQ_TTL:
                return Reply("PIN 확인이 필요합니다. /liquidate 부터 다시 해주세요.")
            return Reply(liquidate(self.d, now))
        return Reply("알 수 없는 버튼입니다.")
