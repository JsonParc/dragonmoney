from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from fastapi.responses import JSONResponse

from stockbot.config import RuntimeConfig
from stockbot.state_file import export_state, import_state
from stockbot.telegram.commands import decide_approval, pin_guard, resume_trading, set_broker_mode
from stockbot.web import views
from stockbot.web.auth import COOKIE, MAX_AGE, Auth, is_https


class LoginBody(BaseModel):
    password: str


def _deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for k, v in patch.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _is_safe_change(body: dict, cur: RuntimeConfig) -> bool:
    """Only changes that make the bot more conservative skip the PIN: pausing, turning auto off,
    paper-mode product options, and re-sending current values."""
    cur_d = cur.model_dump(mode="json")
    for k, v in body.items():
        if k == "rules_paper":
            continue
        if k == "mode" and isinstance(v, dict):
            for mk, mv in v.items():
                if ((mk in ("paused", "halted") and mv is True) or mk in ("pause_reason", "halt_reason")
                        or (mk == "automation" and mv == "semi")):
                    continue
                if cur_d["mode"].get(mk) != mv:
                    return False
            continue
        if isinstance(v, dict) and isinstance(cur_d.get(k), dict):
            if any(cur_d[k].get(sk) != sv for sk, sv in v.items()):
                return False
        elif cur_d.get(k) != v:
            return False
    return True


def build_router(deps, settings, auth: Auth, now_fn: Callable[[], datetime]) -> APIRouter:
    r = APIRouter(prefix="/api")
    need = Depends(auth.require)

    @r.post("/login")
    def login(body: LoginBody, request: Request, response: Response):
        token = auth.login(body.password)
        response.set_cookie(COOKIE, token, max_age=MAX_AGE, httponly=True, samesite="lax", secure=is_https(request))
        return {"ok": True}

    @r.post("/logout")
    def logout(response: Response):
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @r.get("/dashboard", dependencies=[need])
    def dashboard():
        return views.dashboard(deps, now_fn())

    @r.get("/kis-mock", dependencies=[need])
    def kis_mock():
        """C50: the 한투 모의투자 account's holdings, read only (cached 60 s); separate so it never slows /dashboard."""
        from stockbot.broker.mock_view import kis_mock_holdings
        return kis_mock_holdings(deps)

    @r.get("/debates", dependencies=[need])
    def debates(limit: int = 20):
        return views.debates(deps, limit)

    @r.get("/debates/{debate_id}", dependencies=[need])
    def debate(debate_id: int):
        d = views.debate_detail(deps, debate_id)
        if d is None:
            raise HTTPException(404, "토론 기록이 없습니다.")
        return d

    @r.get("/approvals", dependencies=[need])
    def approvals():
        return views.approvals(deps, now_fn())

    @r.post("/approvals/{approval_id}/{decision}", dependencies=[need])
    def decide(approval_id: int, decision: str):
        if decision not in ("approve", "reject"):
            raise HTTPException(404)
        return {"result": decide_approval(deps, approval_id, decision == "approve", now_fn())}

    @r.get("/scoreboard", dependencies=[need])
    def scoreboard():
        return views.scoreboard(deps)

    @r.get("/news", dependencies=[need])
    def news(min_severity: int = 0, hours: int = 72):
        return views.news(deps, now_fn(), min_severity, hours)

    @r.get("/news/memos", dependencies=[need])
    def news_memos(limit: int = 50):
        """C51: the one-line memos of important news the bot keeps after forgetting the raw news."""
        from stockbot.data.news_memory import recent_memos
        return recent_memos(deps, max(1, min(limit, 200)))

    @r.get("/news/urgency", dependencies=[need])
    def news_urgency():
        """C54: emergency triage - today's slots and candidates, recent verdicts, 30-day counts, tag weights."""
        from stockbot.pipeline.urgency import TAG_KO, summary
        return {**summary(deps, now_fn()), "tag_names": TAG_KO}

    def _card():
        from stockbot.cardbot_view import OFF

        card = getattr(deps, "card", None)
        if card is None:
            raise HTTPException(404, OFF)
        return card

    @r.get("/card", dependencies=[need])
    def card_summary():
        """C53: the card bot's balance next to the main bot's, both equity curves, its seat weights."""
        from stockbot import cardbot_view as v
        card = _card()
        return {"summary": v.summary(deps, card, now_fn()), "curves": v.equity_curves(deps, card),
                "weights": v.weights(card)}

    @r.get("/card/debates", dependencies=[need])
    def card_debates(limit: int = 30):
        from stockbot.cardbot_view import debates as card_list
        return card_list(deps, _card(), max(1, min(limit, 200)))

    @r.get("/card/debates/{debate_id}", dependencies=[need])
    def card_debate(debate_id: int):
        from stockbot.cardbot_view import debate as card_one
        from stockbot.debate.cards import CARDS
        d = card_one(deps, _card(), debate_id)
        if d is None:
            raise HTTPException(404, "카드 토론 기록이 없습니다.")
        used = {n["card"] for n in d["graph"]["nodes"] if n.get("kind") == "card"}
        used |= {e["card"] for e in d["graph"]["edges"] if e.get("card")}
        return {**d, "card_names": {c: CARDS[c] for c in sorted(used) if c in CARDS}}

    @r.post("/card/debates/{debate_id}/explain", dependencies=[need])
    def card_explain(debate_id: int):
        from stockbot.cardbot_view import explain
        return {"text": explain(deps, _card(), debate_id, now_fn())}

    @r.get("/health", dependencies=[need])
    def health():
        return deps.health.status()

    @r.get("/settings", dependencies=[need])
    def get_settings():
        return views.settings_view(deps)

    @r.get("/state/export", dependencies=[need])
    def state_export(with_cache: bool = False):
        now = now_fn()
        data = export_state(deps, now, include_cache=with_cache)
        name = f"dragonmoney-state-{now.strftime('%Y%m%d-%H%M')}.json"
        return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @r.post("/state/import", dependencies=[need])
    async def state_import(request: Request):
        body: dict[str, Any] = await request.json()
        res = pin_guard(deps).check(settings, body.get("pin"), now_fn())
        if res == "locked":
            raise HTTPException(429, "PIN을 여러 번 틀려 5분간 잠겼습니다.")
        if res != "ok":
            raise HTTPException(403, "학습 파일을 불러오려면 PIN이 필요합니다.")
        try:
            counts = import_state(deps, body.get("file") or {})
        except ValueError as e:
            raise HTTPException(422, str(e))
        return {"ok": True, "imported": counts}

    @r.patch("/settings", dependencies=[need])
    async def patch_settings(request: Request):
        body: dict[str, Any] = await request.json()
        pin = body.pop("pin", None)
        cur = deps.runtime()
        mode = body.get("mode", {})
        if not _is_safe_change(body, cur):
            res = pin_guard(deps).check(settings, pin, now_fn())
            if res == "locked":
                raise HTTPException(429, "PIN을 여러 번 틀려 5분간 잠겼습니다.")
            if res != "ok":
                raise HTTPException(403, "이 변경에는 PIN이 필요합니다.")
        if mode.get("broker") and mode["broker"] != cur.mode.broker:
            ok, msg = set_broker_mode(deps, mode["broker"], now_fn())
            if not ok:
                raise HTTPException(409, msg)
            cur = deps.runtime()
        # resuming (PIN checked above) = Telegram /resume: clears the pause AND the /stop halt
        resuming = ((cur.mode.paused or cur.mode.halted)
                    and (mode.get("paused") is False or mode.get("halted") is False))
        from stockbot.pause import HALT, USER, pause_reasons
        merged = _deep_merge(cur.model_dump(mode="json"), body)
        mm = merged.get("mode", {})
        reasons = pause_reasons(cur.mode)  # independent reasons (Codex §7.12): never edited raw from the web
        # decided by what THIS request asks (`mode` = the body's), never by the merged state: a plain settings
        # save while paused must not invent a user reason, and an explicit pause while already paused for
        # another reason must still record one (Codex §7.14), like Telegram /pause
        if mode.get("paused") is False:
            reasons = {}
        elif mode.get("paused") is True:
            reasons.setdefault(USER, mode.get("pause_reason") or "웹에서 일시정지")
        if mode.get("halted") is False:
            mm["halt_reason"] = None
        elif mode.get("halted") is True:  # same as Telegram /stop (set_halted)
            if not cur.mode.halted:
                mm["halt_reason"] = mode.get("halt_reason") or "웹에서 긴급 정지"
            reasons.setdefault(HALT, mm.get("halt_reason") or "웹에서 긴급 정지")
        if "mode" in merged:
            mm["pause_reasons"], mm["paused"] = reasons, bool(reasons)
            mm["pause_reason"] = "; ".join(reasons.values()) if reasons else None
        try:
            new = RuntimeConfig.model_validate(merged)
        except Exception as e:
            raise HTTPException(422, f"잘못된 설정값: {e}")
        new._revision = cur._revision
        from stockbot.settings_store import RuntimeConflict
        try:
            deps.save_runtime(new)
        except RuntimeConflict as e:
            raise HTTPException(409, str(e))
        if resuming:  # same as Telegram /resume: also acknowledges the live account's foreign items
            resume_trading(deps)
        return {"ok": True, "runtime": deps.runtime().model_dump(mode="json")}

    @r.post("/orders/{order_id}/resolve", dependencies=[need])
    async def resolve(order_id: int, request: Request):
        """Same as Telegram /resolve (login + PIN). Only the bot's record changes; nothing is sent to KIS."""
        from stockbot.broker.ops import resolve_order

        body: dict[str, Any] = await request.json()
        res = pin_guard(deps).check(settings, body.get("pin"), now_fn())
        if res == "locked":
            raise HTTPException(429, "PIN을 여러 번 틀려 5분간 잠겼습니다.")
        if res != "ok":
            raise HTTPException(403, "주문 정리에는 PIN이 필요합니다.")
        qty, price = body.get("qty"), body.get("price")
        if price is not None and not isinstance(price, bool):
            try:
                price = float(price)
            except (TypeError, ValueError):
                raise HTTPException(422, "가격이 숫자가 아닙니다.")
        ok, msg = resolve_order(deps, order_id, str(body.get("action") or ""), now_fn(), qty=qty, price=price)
        if not ok:
            raise HTTPException(409, msg)
        try:
            deps.notifier.send(msg + " (웹)")
        except Exception:  # the change is already saved
            pass
        return {"ok": True, "message": msg}

    @r.get("/perf", dependencies=[need])
    def perf(period: str = "all", start: str = "", end: str = ""):
        """C48: return over 1m / 3m / 6m / 12m / all, or start~end (YYYY-MM-DD), with the curve for the chart."""
        from stockbot.market_calendar import KST
        from stockbot.report.perf import parse_period, period_stats

        arg = f"{start}~{end}" if start else period
        try:
            s, e, label = parse_period(arg, now_fn().astimezone(KST).date())
        except ValueError as ex:
            raise HTTPException(422, str(ex))
        st = period_stats(deps, s, e)
        return {"label": label, "stats": st}

    @r.get("/redebate", dependencies=[need])
    def redebate_status():
        """Same check as Telegram /redebate (C45): may the latest session's empty debates run again now?"""
        import threading

        from sqlalchemy import func, select

        from stockbot.models import DebateRow
        from stockbot.pipeline.redebate import redebate_check

        session, ids, problem = redebate_check(deps, now_fn())
        # a post-close (scheduled or /redebate) holds this lock while it debates: the page shows "running"
        running = deps.__dict__.setdefault("_post_close_lock", threading.Lock()).locked()
        debated = 0
        if session is not None:
            with deps.session_factory() as s:
                debated = s.execute(select(func.count()).select_from(DebateRow).where(
                    DebateRow.as_of == session, DebateRow.kind == "regular")).scalar() or 0
        return {"session": session.isoformat() if session else None, "empty": len(ids) if not problem else None,
                "allowed": not problem and not running, "reason": problem, "running": running, "debated": debated}

    @r.post("/redebate", dependencies=[need])
    async def redebate_run(request: Request):
        """Same as Telegram /redebate (login + PIN). Runs in the background; the result goes to Telegram."""
        from stockbot.pipeline.redebate import redebate, redebate_check

        body: dict[str, Any] = await request.json()
        res = pin_guard(deps).check(settings, body.get("pin"), now_fn())
        if res == "locked":
            raise HTTPException(429, "PIN을 여러 번 틀려 5분간 잠겼습니다.")
        if res != "ok":
            raise HTTPException(403, "다시 토론하려면 PIN이 필요합니다.")
        now = now_fn()
        session, ids, problem = redebate_check(deps, now)
        if problem:
            raise HTTPException(409, problem)

        def job():
            try:
                text = redebate(deps, now)
            except Exception as e:  # noqa: BLE001
                from stockbot.secrets_filter import redact
                text = redact(f"⚠️ 다시 토론 실패: {type(e).__name__}: {e}")
            deps.notifier.send(text + " (웹)")
        spawn(job)
        return {"ok": True, "message": f"{session} 장을 다시 토론합니다 (빈 토론 {len(ids)}건 정리). "
                                       "몇 분 걸리며, 끝나면 텔레그램으로 결과를 보냅니다."}

    return r


def spawn(fn) -> None:
    """Background work started from a request (tests replace it to run inline)."""
    import threading

    threading.Thread(target=fn, name="web-job", daemon=True).start()
