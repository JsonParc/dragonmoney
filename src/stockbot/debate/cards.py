"""Argument cards: a fixed vocabulary of short English codes seats cite as evidence, counters and risks.

Plain words the models already understand (no codebook to memorise). Which card beats which is NOT
fixed here — it is learned later from graded outcomes. Changing this list only affects new debates.
"""
from __future__ import annotations

CHART_CARDS: dict[str, str] = {
    "UPTREND": "상승 추세",
    "DOWNTREND": "하락 추세",
    "BREAKOUT": "저항선·박스 상향 돌파",
    "BREAKDOWN": "지지선 하향 이탈",
    "RSI_OVERBOUGHT": "RSI 과매수",
    "RSI_OVERSOLD": "RSI 과매도",
    "GOLDEN_CROSS": "단기 이평선이 장기 이평선 상향 돌파",
    "DEAD_CROSS": "단기 이평선이 장기 이평선 하향 돌파",
    "VOL_SPIKE": "거래량 급증",
    "VOL_DRYUP": "거래량 급감",
    "SUPPORT_HOLD": "지지선 지킴",
    "RESISTANCE_REJECT": "저항선에서 밀림",
    "HIGH_VOLATILITY": "변동성 확대",
    "BULLISH_CANDLE": "강세 캔들 패턴",
    "BEARISH_CANDLE": "약세 캔들 패턴",
}

NEWS_CARDS: dict[str, str] = {
    "EARNINGS_BEAT": "실적 예상 상회",
    "EARNINGS_MISS": "실적 예상 하회",
    "GUIDANCE_UP": "가이던스 상향",
    "GUIDANCE_CUT": "가이던스 하향",
    "ANALYST_UPGRADE": "애널리스트 상향",
    "ANALYST_DOWNGRADE": "애널리스트 하향",
    "REGULATORY_RISK": "규제·정책 위험",
    "LEGAL_RISK": "소송·조사 위험",
    "GEOPOLITICAL_SHOCK": "전쟁·지정학 충격",
    "OIL_SPIKE": "유가 급등",
    "RATE_PRESSURE": "금리 상승 압력",
    "MACRO_RISK_OFF": "거시 위험 회피 분위기",
    "MACRO_RISK_ON": "거시 위험 선호 분위기",
    "SECTOR_TAILWIND": "업종 순풍",
    "SECTOR_HEADWIND": "업종 역풍",
    "VALUATION_RICH": "밸류에이션 부담",
    "VALUATION_CHEAP": "밸류에이션 매력",
    "BALANCE_SHEET_STRONG": "재무 건전",
    "BALANCE_SHEET_WEAK": "재무 취약",
    "SIMILAR_CASE_DROP": "과거 유사 사례에서 하락",
    "SIMILAR_CASE_RECOVERY": "과거 유사 사례에서 회복",
}

POLITICAL_CARDS: dict[str, str] = {  # C52: the political seats (REGULATORY_RISK, GEOPOLITICAL_SHOCK stay in news)
    "TARIFF_HIKE": "관세 인상·무역 제재 강화",
    "TARIFF_RELIEF": "관세 인하·무역 합의",
    "SANCTIONS": "제재",
    "ELECTION_RISK": "선거 불확실성",
    "POLICY_SUPPORT": "정부 지원·보조금·우호 정책",
    "FISCAL_RISK": "셧다운·부채한도·재정 불안",
    "POLITICAL_EVENT_DROP": "과거 비슷한 정치 사건 뒤 하락",
    "POLITICAL_EVENT_RECOVERY": "과거 비슷한 정치 사건 뒤 회복",
}

COUNTER_CARDS: dict[str, str] = {
    "PRICED_IN": "이미 가격에 반영됨",
    "FALSE_BREAKOUT": "가짜 돌파 가능성",
    "UNVERIFIED_NEWS": "교차검증 안 된 뉴스",
    "ONE_OFF_EVENT": "일회성 사건",
    "TREND_OVERRIDES": "추세가 신호보다 강함",
    "OVERREACTION": "과잉 반응",
    "LEVERAGE_DECAY": "레버리지 ETF 감쇠",
    "LOW_LIQUIDITY": "거래 부족·체결 위험",
}

CARDS: dict[str, str] = {**CHART_CARDS, **NEWS_CARDS, **POLITICAL_CARDS, **COUNTER_CARDS}

MAX_CARDS = 5
MAX_COUNTERS = 3
MAX_RISKS = 3


def norm_card(v) -> str | None:
    if not isinstance(v, str):
        return None
    code = v.strip().upper()
    return code if code in CARDS else None


def clean_cards(values, limit: int) -> list[str]:
    """Keep known cards only, upper-cased, de-duplicated, in order, at most `limit`. Never raises."""
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for v in values:
        code = norm_card(v)
        if code and code not in out:
            out.append(code)
    return out[:limit]


def vocabulary_text() -> str:
    # codes only: they are plain English, and the Korean glosses would add tokens to every seat call
    def block(title: str, cards: dict[str, str]) -> str:
        return f"[{title}] " + ", ".join(cards)

    return "\n".join([block("차트", CHART_CARDS), block("뉴스·재무·사례", NEWS_CARDS), block("정치", POLITICAL_CARDS),
                      block("반박", COUNTER_CARDS)])
