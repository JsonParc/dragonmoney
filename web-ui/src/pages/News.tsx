import { api, type Cluster, type NewsMemo } from "../api";
import { Badge, useLoad } from "../components";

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
