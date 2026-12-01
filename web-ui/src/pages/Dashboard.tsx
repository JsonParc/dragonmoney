import { Link } from "react-router-dom";
import { Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { Dashboard as Dash, DebateValue } from "../api";
import { pct, usd, won } from "../components";

const cssVar = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

/** Does rebuttal help? The same graded debates, judged by the round-0 vote vs. the final decision. */
function DebateValuePanel({ v }: { v: DebateValue }) {
  const tone = (x: number | null) => (x === null ? "" : x >= 0 ? "up" : "down");
  return (
    <>
      <h2>토론 효과</h2>
      <div className="panel rows">
        {v.n === 0 ? (
          <p className="muted" style={{ margin: 0 }}>아직 채점된 토론이 없어요. 토론 후 5거래일이 지나면 채워져요.</p>
        ) : (
          <>
            <div className="row"><span>채점된 토론</span><span className="num">{v.n}건 · 반박으로 결론이 바뀐 토론 {v.changed}건</span></div>
            <div className="row"><span>1라운드 독립 투표대로 했다면</span><span className={`num ${tone(v.vote_avg_ret)}`}>평균 {pct(v.vote_avg_ret ?? 0)}</span></div>
            <div className="row"><span>반박 후 최종 결론</span><span className={`num ${tone(v.debate_avg_ret)}`}>평균 {pct(v.debate_avg_ret ?? 0)}</span></div>
            {v.equal_avg_ret != null && (
              <div className="row"><span>같은 가중치로 셌다면</span><span className={`num ${tone(v.equal_avg_ret)}`}>평균 {pct(v.equal_avg_ret)} · 결론 달라짐 {v.equal_differs ?? 0}건</span></div>
            )}
            {v.changed > 0 && (
              <div className="row"><span>결론이 바뀐 토론</span><span className="num">토론이 나음 {v.debate_better} · 투표가 나음 {v.vote_better}</span></div>
            )}
          </>
        )}
      </div>
    </>
  );
}

export default function Dashboard({ dash }: { dash: Dash | null; refresh: () => void }) {
  if (!dash) return <p className="muted" style={{ marginTop: 24 }}>불러오는 중…</p>;
  const ret = dash.budget_usd ? dash.equity / dash.budget_usd - 1 : 0;
  const costRatio = dash.cost.cap ? dash.cost.spend / dash.cost.cap : 0;
  return (
    <>
      {(dash.pending_count > 0 || dash.mode.paused || dash.mode.halted) && (
        <section className="panel decide" style={{ marginTop: 16 }}>
          {dash.mode.halted ? (
            <>
              <h2>긴급 정지 중이에요</h2>
              <p>{dash.mode.halt_reason ?? "사용자 긴급 정지"} — 토론·AI·매수·일반 매도를 멈췄어요. 강제 손절은 계속돼요.</p>
              <Link to="/settings" className="btn">설정에서 긴급 정지 해제</Link>
            </>
          ) : dash.mode.paused ? (
            <>
              <h2>신규 매수가 멈춰 있어요</h2>
              <p>{dash.mode.pause_reason ?? "사용자 정지"}</p>
              <Link to="/settings" className="btn">설정에서 재개하기</Link>
            </>
          ) : (
            <>
              <h2>승인을 기다리는 주문 {dash.pending_count}건</h2>
              <p className="muted">오늘 장 시작 전까지 승인하지 않으면 실행되지 않아요.</p>
              <Link to="/approvals" className="btn primary">승인하러 가기</Link>
            </>
          )}
        </section>
      )}

      <h1 className="equity num">{usd(dash.equity)}</h1>
      <p className="muted num">
        투입금 {usd(dash.budget_usd)} 대비 <span className={ret >= 0 ? "up" : "down"}>{pct(ret)}</span> · 현금 {usd(dash.cash)}
      </p>

      {dash.equity_curve.length > 1 && (
        <div className="panel" style={{ height: 200, padding: "12px 4px 4px" }}>
          <ResponsiveContainer>
            <LineChart data={dash.equity_curve}>
              <XAxis dataKey="date" hide />
              <YAxis domain={["auto", "auto"]} hide />
              <Tooltip formatter={(v: number) => usd(v)} labelFormatter={(l) => l} />
              <Line type="monotone" dataKey="equity" name="봇" stroke={cssVar("--chart")} strokeWidth={2} dot={false} isAnimationActive={false} />
              <Line type="monotone" dataKey="spy" name="SPY 보유 시" stroke={cssVar("--muted")} strokeDasharray="4 3" dot={false} isAnimationActive={false} />
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}

      <h2>보유 종목</h2>
      <div className="panel rows">
        {dash.positions.length === 0 && <p className="muted" style={{ margin: 0 }}>지금은 현금만 들고 있어요.</p>}
        {dash.positions.map((p) => (
          <div className="row" key={p.ticker}>
            <div><strong>{p.ticker}</strong><div className="sub num">{p.qty}주 · 평단 {usd(p.avg_price)}</div></div>
            <div style={{ textAlign: "right" }}>
              <div className="num">{usd(p.value)}</div>
              <div className={`sub num ${p.pnl_pct >= 0 ? "up" : "down"}`}>{pct(p.pnl_pct)}</div>
            </div>
          </div>
        ))}
      </div>

      <h2>봇 상태</h2>
      <div className="panel rows">
        <div className="row"><span>데이터·AI 연결</span><span className={dash.failing.length ? "down" : "up"}>{dash.failing.length ? `장애: ${dash.failing.join(", ")}` : "정상"}</span></div>
        <div className="row"><span>이번 달 AI 비용</span><span className={`num ${costRatio >= 0.8 ? "down" : ""}`}>{won(dash.cost.spend)} / {won(dash.cost.cap)}{dash.cost.locks && dash.cost.locks.length ? " · 비용 잠금" : ""}</span></div>
        <div className="row"><span>고점 대비</span><span className="num">{dash.peak_equity == null || dash.drawdown_equity === null ? "계산 불가" : pct(dash.peak_equity ? (dash.drawdown_equity ?? dash.equity) / dash.peak_equity - 1 : 0)}</span></div>
      </div>

      {dash.debate_value && <DebateValuePanel v={dash.debate_value} />}
    </>
  );
}
