import { Link } from "react-router-dom";
import { Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, type CardBot as Card, type CardDebateItem, type Position } from "../api";
import { SEAT_KO, pct, usd, useLoad } from "../components";

export const DIR_KO: Record<string, string> = { buy_side: "매수 쪽", sell_side: "매도 쪽", hold: "보유·관망" };
export const dirKo = (d: string | null) => (d ? DIR_KO[d] ?? d : "결정 없음");
const cssVar = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function Holdings({ positions }: { positions: Position[] }) {
  return (
    <div className="panel rows">
      {positions.length === 0 && <p className="muted" style={{ margin: 0 }}>카드 봇 보유 종목이 없어요.</p>}
      {positions.map((p) => (
        <div className="row" key={p.ticker}>
          <div><strong>{p.ticker}</strong><div className="sub num">{p.qty}주 · 평단 {usd(p.avg_price)}</div></div>
          <div style={{ textAlign: "right" }}>
            <div className="num">{usd(p.value)}</div>
            <div className={`sub num ${p.pnl_pct >= 0 ? "up" : "down"}`}>{pct(p.pnl_pct)}</div>
          </div>
        </div>
      ))}
    </div>
  );
}

/** Both bots' equity on one chart (by date, from the card bot's start). */
function Curves({ curves }: { curves: Card["curves"] }) {
  const by = new Map<string, { date: string; card?: number; main?: number }>();
  curves.main.forEach((r) => by.set(r.date, { ...(by.get(r.date) ?? { date: r.date }), main: r.equity }));
  curves.card.forEach((r) => by.set(r.date, { ...(by.get(r.date) ?? { date: r.date }), card: r.equity }));
  const data = [...by.values()].sort((a, b) => a.date.localeCompare(b.date));
  if (data.length < 2) return <p className="muted">자산 곡선은 장 마감이 두 번 이상 지나면 보여요.</p>;
  return (
    <div style={{ height: 200 }}>
      <ResponsiveContainer>
        <LineChart data={data}>
          <XAxis dataKey="date" hide />
          <YAxis domain={["auto", "auto"]} hide />
          <Tooltip formatter={(v: number) => usd(v)} labelFormatter={(l) => l} />
          <Line type="monotone" dataKey="card" name="카드 봇" stroke={cssVar("--news")} strokeWidth={2} dot={false} isAnimationActive={false} connectNulls />
          <Line type="monotone" dataKey="main" name="기존 봇" stroke={cssVar("--chart")} strokeWidth={2} dot={false} isAnimationActive={false} connectNulls />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

function Debates() {
  const { data, error } = useLoad(() => api.get<CardDebateItem[]>("/card/debates?limit=30"));
  if (error) return <p className="error">{error}</p>;
  return (
    <div className="panel rows">
      {data?.length === 0 && <p className="muted" style={{ margin: 0 }}>아직 카드 토론이 없어요. 기존 봇 장 마감 뒤에 돌아요.</p>}
      {data?.map((d) => (
        <Link className="row" key={d.id} to={`/card/debates/${d.id}`}>
          <div>
            <strong>{d.ticker}</strong>
            <div className="sub num">{d.as_of} · 기존 봇 {d.main_id ? dirKo(d.main_direction) : "토론 없음"}
              {d.agree === true && " · 같음"}{d.agree === false && " · 다름"}</div>
          </div>
          <div style={{ textAlign: "right" }}>
            <div>{dirKo(d.direction)}</div>
            {d.ret != null && <div className={`sub num ${d.ret >= 0 ? "up" : "down"}`}>5일 뒤 {pct(d.ret)}</div>}
          </div>
        </Link>
      ))}
    </div>
  );
}

export default function CardBot() {
  const { data, error } = useLoad(() => api.get<Card>("/card"));
  if (error) return (<><h1>카드 봇</h1><p className="muted">{error.includes("꺼져") ? error : "카드 봇 화면은 서버에서만 보여요."}</p></>);
  if (!data) return null;
  const s = data.summary;
  const rate = (h: number, n: number) => (n ? `${h}/${n} (${Math.round((h / n) * 100)}%)` : "채점 전");
  const tok = (v: number | null) => (v == null ? "—" : Math.round(v).toLocaleString("ko-KR"));
  const ret = (v: number | null) => (v == null ? "—" : pct(v));
  return (
    <>
      <h1>카드 봇</h1>
      <p className="muted">카드로만 토론하고 자기 가상 잔액으로 자동 매매해요. {s.started ? `${s.started}에 기존 봇과 같은 상태(${usd(s.start_equity ?? 0)})에서 출발했어요.` : ""}</p>
      <div className="duo">
        <div className="panel">
          <div className="muted">카드 봇</div>
          <div className="num" style={{ fontSize: 20 }}>{usd(s.card.equity)}</div>
          <div className={`num ${(s.card.return ?? 0) >= 0 ? "up" : "down"}`}>{ret(s.card.return)}</div>
          <div className="sub num">현금 {usd(s.card.cash)}</div>
        </div>
        <div className="panel">
          <div className="muted">기존 봇</div>
          <div className="num" style={{ fontSize: 20 }}>{usd(s.main.equity)}</div>
          <div className={`num ${(s.main.return ?? 0) >= 0 ? "up" : "down"}`}>{ret(s.main.return)}</div>
          <div className="sub num">현금 {usd(s.main.cash)}</div>
        </div>
      </div>
      <div className="panel" style={{ marginTop: 10 }}>
        <Curves curves={data.curves} />
        <p className="num" style={{ margin: "8px 0 0" }}>
          카드 토론 {s.debates}건 · 같은 날 같은 종목 {s.compared}건 중 결론 일치 {s.agree_rate == null ? "—" : `${Math.round(s.agree_rate * 100)}%`}
        </p>
        <p className="num" style={{ margin: "4px 0 0" }}>적중 (5거래일 뒤): 카드 {rate(s.card_hits, s.card_graded)} · 기존 {rate(s.main_hits, s.main_graded)}</p>
        <p className="num" style={{ margin: "4px 0 0" }}>좌석 1회 평균 출력 토큰: 카드 {tok(s.tokens_card)} · 기존 {tok(s.tokens_main)}</p>
        <p className="muted" style={{ margin: "4px 0 0" }}>{s.note}</p>
      </div>
      <h2>카드 봇 보유 종목</h2>
      <Holdings positions={s.card.positions} />
      <h2>카드 토론</h2>
      <Debates />
      <h2>카드 봇 좌석 가중치</h2>
      <div className="panel rows">
        {Object.entries(data.weights).map(([seat, w]) => (
          <div className="row" key={seat}><span>{SEAT_KO[seat] ?? seat}</span><span className="num">{w.toFixed(2)}</span></div>
        ))}
      </div>
    </>
  );
}
