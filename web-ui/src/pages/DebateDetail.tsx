import { useState } from "react";
import { useParams } from "react-router-dom";
import { api, type DebateDetail as Detail, type Opinion } from "../api";
import { ACTION_KO, DebateFloor, SEAT_KO, VoteBar, useLoad } from "../components";

/** C47 '카드 기록 보기': every round, every seat, with what each card means. */
function CardLog({ d }: { d: Detail }) {
  const names = d.card_names ?? {};
  const ko = (c: string) => (names[c] ? `${c} (${names[c]})` : c);
  const used: Record<string, number> = {};
  d.rounds.forEach((r) => r.forEach((o) => (o.cards ?? []).forEach((c) => { used[c] = (used[c] ?? 0) + 1; })));
  const top = Object.entries(used).sort((a, b) => b[1] - a[1]).slice(0, 5);
  return (
    <div className="panel rows">
      {top.length > 0 && (
        <p style={{ margin: 0 }}>가장 많이 쓴 근거: {top.map(([c, n]) => `${ko(c)} ${n}회`).join(", ")}</p>
      )}
      {d.rounds.map((r, i) => (
        <div key={i}>
          <strong>{i === 0 ? "첫 발언" : `반박 ${i}라운드`}</strong>
          {r.map((o) => (
            <div className="opinion" key={`${i}-${o.seat_id}`}>
              <div className={`who ${o.team}`}>{SEAT_KO[o.seat_id] ?? o.seat_id} · {o.valid ? ACTION_KO[o.action] ?? o.action : "기권"}</div>
              {!o.valid ? <p className="muted">{abstainText(o)} (카드 없음)</p> : (
                <ul style={{ margin: "4px 0", paddingLeft: 18 }}>
                  <li>근거: {(o.cards ?? []).length ? (o.cards ?? []).map(ko).join(", ") : "없음"}</li>
                  {(o.risks ?? []).length > 0 && <li>스스로 꼽은 위험: {(o.risks ?? []).map(ko).join(", ")}</li>}
                  {(o.counters ?? []).map((c, k) => (
                    <li key={k}>반박: {SEAT_KO[c.target] ?? c.target}의 {ko(c.card)} → {ko(c.counter)}</li>
                  ))}
                </ul>
              )}
            </div>
          ))}
        </div>
      ))}
    </div>
  );
}

/** C49: why a seat abstained. A provider limit/outage is not the seat's fault (no penalty); a bad answer is. */
function abstainText(o: Opinion): string {
  if (o.fail === "provider") return "AI 사용량 한도·장애로 답을 받지 못해 기권했어요 (좌석 잘못이 아니라 감점 없음).";
  if (o.fail === "format") return "AI 답이 정해진 형식이 아니어서 기권 처리됐어요.";
  return "응답 실패로 기권 처리됐어요.";
}

function Cards({ o }: { o: Opinion }) {
  const cards = o.cards ?? [], risks = o.risks ?? [], counters = o.counters ?? [];
  if (!cards.length && !risks.length && !counters.length) return null;
  return (
    <div className="cards">
      {cards.map((c) => <span className="card" key={c}>{c}</span>)}
      {risks.map((c) => <span className="card risk" key={`r-${c}`} title="스스로 꼽은 위험">⚠ {c}</span>)}
      {counters.map((c, i) => (
        <span className="card counter" key={`c-${i}`}>{SEAT_KO[c.target] ?? c.target}의 {c.card} → {c.counter}</span>
      ))}
    </div>
  );
}

export default function DebateDetail() {
  const { id } = useParams();
  const { data: d, error } = useLoad(() => api.get<Detail>(`/debates/${id}`), [id]);
  const [showCards, setShowCards] = useState(false);
  if (error) return <p className="error" style={{ marginTop: 24 }}>{error}</p>;
  if (!d) return <p className="muted" style={{ marginTop: 24 }}>불러오는 중…</p>;
  const final = d.rounds[d.rounds.length - 1] ?? [];
  const verdict = d.deadlock ? "교착 — 거래하지 않음" : d.resolved ? ACTION_KO[d.resolved.action] ?? d.resolved.action : "결정 없음";
  return (
    <>
      <h1>{d.ticker} {d.kind === "emergency" ? "긴급 토론" : "토론"}</h1>
      <p className="muted">{d.as_of} · 결론: <strong style={{ color: "var(--ink)" }}>{verdict}</strong>
        {d.resolved?.rebuy_price ? ` (되살 가격 $${d.resolved.rebuy_price})` : ""}
        {d.resolved?.switch_to ? ` → ${d.resolved.switch_to}` : ""}</p>

      <section className="panel" style={{ marginTop: 12 }}>
        <DebateFloor rounds={d.rounds} direction={d.direction} switched={d.persuasion.switched_seats} />
        <VoteBar shares={d.shares} />
        {d.persuasion.persuading_team && (
          <p style={{ marginTop: 10 }}>
            {d.persuasion.persuading_team === "chart" ? "차트팀" : "뉴스팀"}이 {d.persuasion.switched_seats.map((s) => SEAT_KO[s] ?? s).join(", ")}을(를) 설득했어요.
            결과가 맞으면 보너스, 틀리면 감점됩니다.
          </p>
        )}
      </section>

      {d.referee_summary && (<><h2>심판 요약</h2><div className="panel"><p style={{ margin: 0 }}>{d.referee_summary}</p></div></>)}

      <h2>최종 발언</h2>
      <div className="panel rows">
        {final.map((o) => (
          <div className="opinion" key={o.seat_id}>
            <div className={`who ${o.team}`}>{SEAT_KO[o.seat_id] ?? o.seat_id} · {o.valid ? <>{ACTION_KO[o.action] ?? o.action} <span className="muted num">확신 {Math.round(o.confidence * 100)}%</span></> : "기권"}</div>
            <p>{o.valid ? o.rationale : abstainText(o)}</p>
            {!o.valid && o.error && <p className="muted" style={{ fontSize: 13, margin: 0 }}>{o.error}</p>}
            {o.valid && <Cards o={o} />}
          </div>
        ))}
      </div>

      <h2>
        <button className="btn" onClick={() => setShowCards((v) => !v)}>
          🃏 {showCards ? "카드 기록 닫기" : "카드 기록 보기"}
        </button>
      </h2>
      {showCards && <CardLog d={d} />}
    </>
  );
}
