import { Link } from "react-router-dom";
import { api, type Cluster, type NewsMemo, type Urgency } from "../api";
import { Badge, pct, useLoad } from "../components";

/** C54: at most N emergency debates per US session, best priority first; every candidate graded against the real move. */
function Triage() {
  const { data } = useLoad(() => api.get<Urgency>("/news/urgency"));
  if (!data) return null;
  const st = data.stats;
  const tag = (k: string) => data.tag_names[k] ?? k;
  const p = (v: number | null) => (v == null ? "—" : pct(v));
  return (
    <>
      <h2>긴급 후보 채점</h2>
      <p className="muted">미국 장 하나에 {data.max}번까지 우선도 높은 순으로 긴급 토론해요 (기준 {data.threshold}). 다음 장에서 평소 하루 움직임의 2배 넘게 움직였으면 "진짜 긴급"으로 채점하고, 뉴스 종류별 가중치를 조정해요.</p>
      <div className="panel rows">
        <div className="row"><span>이번 장({data.session}) 사용</span><span className="num">{data.used}/{data.max}</span></div>
        {data.today.map((r) => (
          <div className="row" key={r.id}>
            <div><strong>{r.ticker}</strong> <span className="sub">{r.headline.slice(0, 70)}</span></div>
            <div className="num" style={{ textAlign: "right", whiteSpace: "nowrap" }}>
              {r.priority.toFixed(1)}{" "}
              {r.debate_id ? <Link to={`/debates/${r.debate_id}`}>토론 #{r.debate_id}</Link> : <span className="muted">{r.eligible ? "대기" : "기준 미달"}</span>}
            </div>
          </div>
        ))}
      </div>
      <div className="panel rows" style={{ marginTop: 10 }}>
        <div className="row sub"><span>최근 채점 (첫 장 움직임 / 평소)</span><span /></div>
        {data.recent.length === 0 && <p className="muted" style={{ margin: 0 }}>아직 채점한 후보가 없어요. 장 마감 뒤에 채점해요.</p>}
        {data.recent.map((r) => (
          <div className="row" key={r.id}>
            <div><strong>{r.ticker}</strong> <span className="sub num">{r.session} · {r.debate_id ? `토론함 (결정 효과 ${p(r.effect)})` : "토론 안 함"}</span></div>
            <div className="num" style={{ textAlign: "right" }}>
              {p(r.move)} / {p(r.typical)}{" "}
              <span className={r.urgent ? "down" : "muted"}>{r.urgent == null ? "판정 불가" : r.urgent ? "긴급" : "아님"}</span>
            </div>
          </div>
        ))}
      </div>
      <p className="num" style={{ margin: "8px 0 0" }}>30일: 토론 {st.debated}건 중 진짜 긴급 {st.hits} · 헛경보 {st.false_alarms} · 놓친 긴급 {st.missed} · 조용히 넘긴 것 {st.quiet}</p>
      <p className="muted" style={{ margin: "4px 0 0" }}>
        {Object.keys(data.weights).length ? "가중치 바뀐 뉴스 종류: " + Object.entries(data.weights).map(([k, v]) => `${tag(k)} ${v.toFixed(2)}`).join(" · ") : "뉴스 종류 가중치: 아직 모두 1.00"}
      </p>
    </>
  );
}

/** C51: what the bot remembers. Hidden where the API is not there (static learning-file site). */
function Memos() {
  const { data, error } = useLoad(() => api.get<NewsMemo[]>("/news/memos?limit=50"));
  if (error || !data) return null;
  return (
    <>
      <h2>기억한 중요 뉴스</h2>
      <p className="muted">중요한 뉴스만 한 줄로 남겨요. 원문과 작은 뉴스는 7일 뒤 지워요.</p>
      <div className="panel rows">
        {data.length === 0 && <p className="muted" style={{ margin: 0 }}>아직 기억한 뉴스가 없어요.</p>}
        {data.map((m) => (
          <div className="row" key={m.id} style={{ display: "block" }}>
            <div><Badge v={m.verification} /><span className="sev num">{m.last_seen.slice(0, 10)} · 출처 {m.sources}곳 · 심각도 {m.severity}</span></div>
            <div style={{ marginTop: 4 }}>{m.headline}</div>
            {m.tickers.length > 0 && <div className="sub">{m.tickers.join(", ")}</div>}
          </div>
        ))}
      </div>
    </>
  );
}

export default function News() {
  const { data, error } = useLoad(() => api.get<Cluster[]>("/news?hours=72"));
  const sorted = [...(data ?? [])].sort((a, b) => b.severity - a.severity || b.last_seen.localeCompare(a.last_seen));
  return (
    <>
      <h1>뉴스 감시</h1>
      <p className="muted">같은 사건을 여러 매체가 보도했는지 대조해요. 확인된 뉴스로만 긴급 토론을 엽니다. 뉴스 자체는 텔레그램으로 보내지 않아요.</p>
      <Triage />
      <h2>최근 뉴스</h2>
      {error && <p className="error">{error}</p>}
      <div className="panel rows">
        {sorted.length === 0 && <p className="muted" style={{ margin: 0 }}>최근 3일 동안 모은 뉴스가 없어요.</p>}
        {sorted.map((c) => (
          <div className="row" key={c.id} style={{ display: "block" }}>
            <div><Badge v={c.verification} /><span className="sev num">출처 {c.independent_sources}곳 · 심각도 {c.severity}</span></div>
            <div style={{ marginTop: 4 }}>{c.headline}</div>
            {c.tickers.length > 0 && <div className="sub">{c.tickers.join(", ")}</div>}
          </div>
        ))}
      </div>
      <Memos />
    </>
  );
}
