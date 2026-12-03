from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from stockbot.debate.cards import vocabulary_text
from stockbot.debate.schema import Opinion, OpinionBody, Team
from stockbot.debate.seats import Seat
from stockbot.llm.base import LLMRequest
from stockbot.signals.regression import GUIDANCE as REGRESSION_GUIDANCE, VERSION as REGRESSION_VERSION

if TYPE_CHECKING:
    from stockbot.debate.engine import DebateContext

_RULES = """규칙:
- 반드시 아래 행동 중 하나를 고른다. "모르겠다", 기권, 판단 보류는 허용되지 않는다. 보유 유지(HOLD)를 고를 때도 근거를 댄다.
- 허용 행동: {allowed}
- 판단 기준 기간: 지금부터 {horizon}거래일 뒤의 가격으로 채점된다. 두 팀 모두 같은 기준이다. 더 긴 전망은 이 기간에 미칠 영향으로만 반영한다.
- size_pct: BUY/ADD는 투입금 대비 비중(0~1), TRIM은 보유 수량 중 매도 비율(0~1).
- SELL_REBUY(지금 팔고 싸게 되사기)는 rebuy_price(되살 가격)를 반드시 넣는다. expected_drop_pct(예상 하락률, 음수)도 넣는다.
- SWITCH(팔고 다른 종목 매수)는 switch_to(티커)를 반드시 넣는다.
- 상대 팀의 논리가 더 설득력 있으면 입장을 바꿔도 된다. 결과가 맞았을 때만 설득 보너스가 주어지고, 틀린 쪽으로 설득하면 감점된다.
- cards: 판단 근거 카드 1~5개. risks: 내 판단이 틀릴 수 있는 가장 큰 이유 카드 1~3개. 둘 다 아래 카드 목록의 코드만 쓴다.
- counters: 반박 라운드에서 다른 좌석의 카드를 반박할 때 [{{"target": "좌석ID", "card": "상대 카드", "counter": "반박 카드"}}].
- rationale은 1~2문장으로 짧게.
- 출력은 설명 없이 JSON 객체 하나만. 스키마:
{schema}"""

_REFEREE_SYSTEM = "너는 투자 토론의 심판이자 리스크 관리자다. 투표권은 없고 공정하게 요약한다."
# C45: current free models think before they answer, and the thinking counts against max_tokens (gemini-3.5-flash
# used ~700 thinking tokens on a seat prompt, then ~270 for the JSON; at 700 every answer was cut off). The
# thinking itself is left at the model default (no change to how they decide); only the room is larger.
SEAT_MAX_TOKENS = 2000
REFEREE_MAX_TOKENS = 1500
_HELD_ACTIONS = "ADD, HOLD, TRIM, SELL, SELL_REBUY, SWITCH"
_NEW_ACTIONS = "BUY, HOLD"


def prompt_version() -> str:
    """Short hash of every prompt template, persona and card list: changes whenever the prompts do."""
    import hashlib

    from stockbot.debate.seats import DEFAULT_SEATS

    parts = [_RULES, _HELD_ACTIONS, _NEW_ACTIONS, _schema(), vocabulary_text(), _REFEREE_SYSTEM,
             REGRESSION_GUIDANCE, REGRESSION_VERSION]
    parts += [f"{s.seat_id}|{s.role_ko}|{s.persona}" for s in DEFAULT_SEATS]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]


def _type_text(v: dict, defs: dict) -> str:
    """One field's type as plain words ("number 0~1 또는 null"). C45: the raw JSON-schema form of an optional
    field ([{"type": "number"}, {"type": "null"}]) was copied literally by some models ("size_pct": [0.2, null])."""
    if "$ref" in v:
        d = defs.get(v["$ref"].split("/")[-1], {})
        return "|".join(d["enum"]) if "enum" in d else "object"
    if "anyOf" in v:
        return " 또는 ".join(_type_text(x, defs) for x in v["anyOf"])
    t = v.get("type", "")
    if t == "array":
        return f"array of {_type_text(v.get('items', {}), defs) or 'any'}"
    if "minimum" in v and "maximum" in v:
        return f"{t} {v['minimum']}~{v['maximum']}"
    return t or "object"


def _schema() -> str:
    schema = OpinionBody.model_json_schema()
    defs = schema.get("$defs", {})
    return json.dumps({k: _type_text(v, defs) for k, v in schema["properties"].items()}, ensure_ascii=False)


def _anon(text: str, ticker: str, as_of_iso: str) -> str:
    text = re.sub(rf"\b{re.escape(ticker)}\b", "종목 A", text)
    text = text.replace(as_of_iso, "D일")
    return re.sub(r"\b(19|20)\d{2}-\d{2}-\d{2}\b", "D일 전후", text)


def seat_prompt(seat: Seat, ctx: "DebateContext", round: int, prior: list[Opinion], horizon: int = 5) -> LLMRequest:
    allowed = _HELD_ACTIONS if ctx.holding else _NEW_ACTIONS
    system = (f"너는 미국 주식 매매 토론에 참여한 {'차트팀' if seat.team == Team.CHART else '뉴스팀'}의 "
              f"'{seat.role_ko}'다.\n{seat.persona}\n\n" + _RULES.format(allowed=allowed, schema=_schema(), horizon=horizon)
              + "\n\n카드 목록:\n" + vocabulary_text())
    lines = evidence_lines(seat, ctx)
    if round >= 1 and prior:
        lines.append(f"\n[직전 라운드 의견 — 반박 라운드 {round}]")
        for o in prior:
            team = "차트팀" if o.team == Team.CHART else "뉴스팀"
            status = "" if o.valid else " (무효)"
            cards = f" [카드 {', '.join(o.cards)}]" if o.cards else ""
            lines.append(f"- {o.seat_id} ({team}){status}: {o.action} 확신 {o.confidence:.2f}{cards} — {o.rationale}")
        lines.append("상대 팀 근거를 검토하고 최종 입장을 JSON으로 다시 제출하라.")
    return finish_request(seat, ctx, system, lines, SEAT_MAX_TOKENS)


def finish_request(seat: Seat, ctx: "DebateContext", system: str, lines: list[str], max_tokens: int) -> LLMRequest:
    user = "\n".join(lines)
    if ctx.anonymize:
        user = _anon(user, ctx.ticker, ctx.as_of.isoformat())
    image = ctx.chart_png if (seat.uses_image and seat.team == Team.CHART) else None
    return LLMRequest(system=system, user=user, image_png=image, max_tokens=max_tokens)


def evidence_lines(seat: Seat, ctx: "DebateContext") -> list[str]:
    """What a seat sees about the stock (its team's inputs only). Shared by the real and the card debate (C53)."""
    lines = [f"종목: {ctx.ticker} ({ctx.sector})", f"기준일: {ctx.as_of.isoformat()}", f"현재가: {ctx.last_price:.2f}",
             f"토론 종류: {'긴급 토론' if ctx.kind == 'emergency' else '정기 토론'}"]
    if ctx.product_note:
        lines.append(f"상품 정보: {ctx.product_note} — 레버리지·인버스 ETF는 매일 재조정되어 오래 들고 있으면 "
                     "기초지수가 제자리여도 가격이 감쇠할 수 있다. 보유 기간과 변동성을 반드시 고려할 것.")
    if ctx.holding:
        h = ctx.holding
        lines.append(f"보유 중: {h.qty}주, 평단 {h.avg_price:.2f}, 손익 {h.pnl_pct:+.1%}")
    else:
        lines.append("미보유 (신규 매수 검토)")
    if seat.team == Team.CHART:
        lines.append("\n[차트 신호]")
        lines += [f"- {s}" for s in ctx.chart_signals] or ["- 특이 신호 없음"]
        lines.append("[지표] " + ", ".join(f"{k}={v:.2f}" for k, v in ctx.indicator_summary.items()))
        if seat.uses_image and ctx.chart_png:
            lines.append("(첨부된 6개월 차트 이미지도 참고)")
        if seat.seat_id == "chart_political":  # C52: dates and kinds only, never the news text
            lines.append("[정치 사건 뒤 이 종목 가격 반응: 날짜 종류(심각도) → 1·5거래일 수익률]")
            lines += [f"- {x}" for x in ctx.political_reactions] or [
                "- 정치 사건 기록 없음 (기록이 쌓이는 중: 일반적인 패턴으로 추정하되 그렇다고 밝힐 것)"]
    else:
        lines.append("\n[뉴스 (교차검증 상태 포함)]")
        lines += [f"- {n}" for n in ctx.news_digest] or ["- 관련 뉴스 없음"]
        lines.append("[거시]")
        lines += [f"- {m}" for m in ctx.macro_digest] or ["- 데이터 없음"]
        if seat.seat_id == "news_political":  # C52
            lines.append("[정치·정책 뉴스 72시간 (종목과 직접 관련 없어도 포함, 교차검증 상태 포함)]")
            lines += [f"- {x}" for x in ctx.political_digest] or ["- 최근 72시간 정치·정책 뉴스 없음"]
        if seat.seat_id == "news_fundamental":
            lines.append("[재무제표 지표]")
            lines += [f"- {x}" for x in ctx.fundamentals_digest] or ["- 재무 데이터 없음"]
        if seat.seat_id == "news_case" or ctx.case_digest:
            lines.append("[과거 유사 사례]")
            lines.append(ctx.case_digest or "- 사례집 미구축 (일반적 패턴으로 추정할 것)")
    if ctx.regression and (seat.team == Team.CHART or seat.seat_id == "news_macro"):
        lines.append("\n[회귀분석: Python 계산]")
        lines.append(REGRESSION_GUIDANCE)
        lines.append(json.dumps(ctx.regression, ensure_ascii=False, allow_nan=False,
                               separators=(",", ":")))
    if ctx.scoreboard_text:
        lines.append("\n[점수판]\n" + ctx.scoreboard_text)
    return lines


def referee_prompt(ctx: "DebateContext", final: list[Opinion], direction: str | None, deadlock: bool) -> LLMRequest:
    lines = [f"종목 {ctx.ticker}, 기준일 {ctx.as_of.isoformat()} 토론 최종 의견:"]
    for o in final:
        lines.append(f"- {o.seat_id}: {o.action} ({o.confidence:.2f}) {o.rationale}")
    lines.append(f"결론: {'교착(결정 없음)' if deadlock else direction or '결정 없음'}")
    lines.append("양측 핵심 논거와 결론, 리스크를 한국어 3~4문장으로 요약하라.")
    user = "\n".join(lines)
    if ctx.anonymize:
        user = _anon(user, ctx.ticker, ctx.as_of.isoformat())
    return LLMRequest(system=_REFEREE_SYSTEM, user=user, max_tokens=REFEREE_MAX_TOKENS, want_json=False)
