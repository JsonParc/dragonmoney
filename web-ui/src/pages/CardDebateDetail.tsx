import { useState } from "react";
import { useParams } from "react-router-dom";
import { api, type CardDebate, type CardOpinion, type GraphEdge, type GraphNode } from "../api";
import { ACTION_KO, SEAT_KO, useLoad } from "../components";
import { dirKo } from "./CardBot";

const REL_KO: Record<string, string> = {
  SUPPORT: "지지", REBUT: "반박", CUT_LINK: "연결 끊기", DENY_FACT: "사실 부정", PRICED_IN: "이미 반영",
};
const REL_COLOR: Record<string, string> = {
  SUPPORT: "#3d9a62", REBUT: "#d0503a", CUT_LINK: "#d08a1e", DENY_FACT: "#8a5cc2", PRICED_IN: "#8a9692",
};
const SEAT_ORDER = Object.keys(SEAT_KO);

function Seat({ o }: { o: CardOpinion }) {
  if (!o.valid) return <div className="row sub"><span>{SEAT_KO[o.seat_id] ?? o.seat_id}</span><span>기권 — {o.error ?? o.fail}</span></div>;
  return (
    <div className="row" style={{ display: "block" }}>
      <div><strong>{SEAT_KO[o.seat_id] ?? o.seat_id}</strong> <span className="muted">{ACTION_KO[o.action] ?? o.action} · 확신 {o.confidence.toFixed(2)}</span></div>
      <div>
        {o.plays.map((p) => (
          <span key={p.id} className={`chip ${p.sign === "+" ? "plus" : "minus"}`} title={`${p.id} ${p.term === "short" ? "단기" : "중기"}`}>
            {p.id} {p.card} {p.sign}{p.power}{p.term === "short" ? "s" : "m"}
          </span>
        ))}
      </div>
      {o.chains.length > 0 && <div className="sub">연결: {o.chains.map((c) => c.join(" → ")).join(" · ")}</div>}
      {o.replies.length > 0 && (
        <div className="sub">응답: {o.replies.map((r) => `${SEAT_KO[r.to.split(".")[0]] ?? r.to.split(".")[0]}.${r.to.split(".")[1]} ${REL_KO[r.rel] ?? r.rel}${r.card ? ` (${r.card})` : ""}`).join(" · ")}</div>
      )}
    </div>
  );
}

/** Seats as columns, rounds as bands; each seat's position on top, its cards below; chain, reply and carry
 *  edges between them. */
function Graph({ nodes, edges }: { nodes: GraphNode[]; edges: GraphEdge[] }) {
  if (!nodes.length) return <p className="muted">그래프가 비어 있어요 (모든 좌석 기권).</p>;
  const seats = [...new Set(nodes.map((n) => n.seat))].sort((a, b) => SEAT_ORDER.indexOf(a) - SEAT_ORDER.indexOf(b));
  const rounds = Math.max(...nodes.map((n) => n.round)) + 1;
  const maxCards = Math.max(1, ...seats.flatMap((s) => [...Array(rounds).keys()].map((r) =>
    nodes.filter((n) => n.kind === "card" && n.seat === s && n.round === r).length)));
  const colW = 96, band = 40 + maxCards * 22;
  const pos = new Map<string, { x: number; y: number }>();
  nodes.forEach((n) => {
    const x = 48 + seats.indexOf(n.seat) * colW;
    const y0 = 24 + n.round * band;
    if (n.kind === "seat") pos.set(n.id, { x, y: y0 });
    else {
      const k = nodes.filter((m) => m.kind === "card" && m.seat === n.seat && m.round === n.round).indexOf(n);
      pos.set(n.id, { x, y: y0 + 26 + k * 22 });
    }
  });
  const W = 48 + seats.length * colW, H = 24 + rounds * band;
  const color = (e: GraphEdge) => (e.kind === "reply" ? REL_COLOR[e.rel ?? ""] ?? "#888" : e.kind === "chain" ? "var(--ink)" : "var(--line)");
  return (
    <div className="graph-wrap panel">
      <svg width={W} height={H} role="img" aria-label="카드 토론 그래프">
        {[...Array(rounds).keys()].map((r) => (
          <text key={r} x={4} y={24 + r * band + 4}>{r === 0 ? "처음" : `반박${r}`}</text>
        ))}
        {edges.filter((e) => e.kind !== "plays").map((e, i) => {
          const a = pos.get(e.src), b = pos.get(e.dst);
          if (!a || !b) return null;
          return <line key={i} x1={a.x} y1={a.y} x2={b.x} y2={b.y} style={{ stroke: color(e) }} strokeWidth={e.kind === "reply" ? 1.6 : 1.2}
            strokeDasharray={e.kind === "carry" ? "3 3" : undefined} opacity={0.85}><title>{e.kind} {e.rel ?? ""} {e.card ?? ""}</title></line>;
        })}
        {nodes.map((n) => {
          const p = pos.get(n.id)!;
          if (n.kind === "seat") {
            return (
              <g key={n.id}>
                <rect x={p.x - 40} y={p.y - 10} width={80} height={18} rx={9} style={{ fill: n.team === "chart" ? "var(--chart-soft)" : "var(--news-soft)" }} />
                <text x={p.x} y={p.y + 3} textAnchor="middle">{SEAT_KO[n.seat] ?? n.seat} {n.action}</text>
              </g>
            );
          }
          return (
            <g key={n.id}>
              <circle cx={p.x - 34} cy={p.y} r={3 + (n.power ?? 1)} style={{ fill: n.sign === "+" ? "var(--up)" : "var(--down)" }} />
              <text x={p.x - 26} y={p.y + 3}>{(n.card ?? "").slice(0, 13)}</text>
            </g>
          );
        })}
      </svg>
      <div className="legend">
        {Object.entries(REL_KO).map(([k, v]) => <span key={k}><i style={{ background: REL_COLOR[k] }} />{v}</span>)}
        <span>검은 선 = 연결(원인→결과) · 점선 = 다음 라운드에도 같은 카드</span>
      </div>
    </div>
  );
}

export default function CardDebateDetail() {
  const { id } = useParams();
  const { data, error, reload } = useLoad(() => api.get<CardDebate>(`/card/debates/${id}`), [id]);
  const [busy, setBusy] = useState(false);
  const [text, setText] = useState<string | null>(null);
  if (error) return <p className="error">{error}</p>;
  if (!data) return null;
  const explanation = text ?? (data.explanation || null);
  return (
    <>
      <h1>{data.ticker} 카드 토론</h1>
      <p className="muted num">#{data.id} · {data.as_of} · 결론 {dirKo(data.direction)} · 기존 봇 {data.main ? dirKo(data.main.direction) : "같은 날 토론 없음"} · AI 호출 {data.calls ?? "—"}회</p>
      <h2>자연어 설명</h2>
      <div className="panel">
        {explanation ? <p style={{ margin: 0 }}>{explanation}</p> : (
          <button className="btn primary" disabled={busy} onClick={async () => {
            setBusy(true);
            try { setText((await api.post<{ text: string }>(`/card/debates/${data.id}/explain`)).text); reload(); }
            catch (x) { setText((x as Error).message); } finally { setBusy(false); }
          }}>{busy ? "설명 만드는 중…" : "🗣 자연어로 설명 (AI 1회)"}</button>
        )}
      </div>
      <h2>그래프</h2>
      <Graph nodes={data.graph.nodes} edges={data.graph.edges} />
      {data.card_rounds.map((ops, r) => (
        <div key={r}>
          <h2>{r === 0 ? "처음 라운드" : `반박 ${r}`}</h2>
          <div className="panel rows">{ops.map((o) => <Seat key={o.seat_id} o={o} />)}</div>
        </div>
      ))}
      <h2>카드 뜻</h2>
      <div className="panel rows">
        {Object.entries(data.card_names).map(([c, ko]) => <div className="row" key={c}><span className="num">{c}</span><span>{ko}</span></div>)}
      </div>
    </>
  );
}
