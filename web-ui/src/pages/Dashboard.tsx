import { useState } from "react";
import { Link } from "react-router-dom";
import { Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, type Dashboard as Dash, type DebateValue, type KisMock, type Perf, type Position } from "../api";
import { pct, usd, useLoad, won } from "../components";

const cssVar = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

const PERIODS: [string, string][] = [["1m", "1개월"], ["3m", "3개월"], ["6m", "6개월"], ["12m", "12개월"], ["all", "전체"], ["custom", "직접"]];

/** C48: return over 1 / 3 / 6 / 12 months, everything, or a range the user picks (bot vs SPY, % from the start).
 *  Falls back to the plain equity chart where /api/perf is not available (the static learning-file site). */
function PerfPanel({ fallback }: { fallback: Dash["equity_curve"] }) {
  const [period, setPeriod] = useState("all");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [range, setRange] = useState<{ from: string; to: string } | null>(null);
  const q = period === "custom" ? (range ? `start=${range.from}&end=${range.to}` : null) : `period=${period}`;
  const { data, error } = useLoad(() => (q ? api.get<Perf>(`/perf?${q}`) : Promise.resolve(null)), [q]);
  const st = data?.stats;
  const tone = (x: number | null | undefined) => (x == null ? "" : x >= 0 ? "up" : "down");
  if (error && !data && period === "all") {
    return fallback.length > 1 ? (
      <div className="panel" style={{ height: 200, padding: "12px 4px 4px" }}>
        <ResponsiveContainer>
          <LineChart data={fallback}>
            <XAxis dataKey="date" hide />
            <YAxis domain={["auto", "auto"]} hide />
            <Tooltip formatter={(v: number) => usd(v)} labelFormatter={(l) => l} />
            <Line type="monotone" dataKey="equity" name="봇" stroke={cssVar("--chart")} strokeWidth={2} dot={false} isAnimationActive={false} />
            <Line type="monotone" dataKey="spy" name="SPY 보유 시" stroke={cssVar("--muted")} strokeDasharray="4 3" dot={false} isAnimationActive={false} />
          </LineChart>
        </ResponsiveContainer>
      </div>
    ) : null;
  }
  return (
    <>
      <h2>기간 수익률</h2>
      <div className="panel">
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
          {PERIODS.map(([k, label]) => (
            <button key={k} className={`btn ${period === k ? "primary" : ""}`} onClick={() => setPeriod(k)}>{label}</button>
          ))}
        </div>
        {period === "custom" && (
          <form style={{ display: "flex", flexWrap: "wrap", gap: 6, marginTop: 8, alignItems: "center" }}
            onSubmit={(e) => { e.preventDefault(); if (from) setRange({ from, to: to || "" }); }}>
            <input type="date" value={from} onChange={(e) => setFrom(e.target.value)} aria-label="시작 날짜" />
            <span>~</span>
            <input type="date" value={to} onChange={(e) => setTo(e.target.value)} aria-label="끝 날짜 (비우면 지금까지)" />
            <button className="btn primary" disabled={!from}>보기</button>
          </form>
        )}
        {error && <p className="error">{error}</p>}
        {data && !st && <p className="muted" style={{ marginBottom: 0 }}>{data.label}: 이 기간에는 아직 기록이 없어요.</p>}
        {st && (
          <>
            <p style={{ margin: "10px 0 4px" }}>
              {data?.label} ({st.start} ~ {st.end}{st.partial ? ", 기록 시작일부터" : ""}){" "}
              <strong className={`num ${tone(st.ret)}`}>{pct(st.ret ?? 0)}</strong>
              <span className="muted num"> · SPY {st.spy_ret == null ? "-" : pct(st.spy_ret)} · 최대 낙폭 {pct(st.mdd)}</span>
            </p>
            <p className="muted num" style={{ margin: 0 }}>{usd(st.equity_start)} → {usd(st.equity_end)}</p>
            <div style={{ height: 200, marginTop: 8 }}>
              <ResponsiveContainer>
                <LineChart data={st.curve}>
                  <XAxis dataKey="date" hide />
                  <YAxis domain={["auto", "auto"]} hide />
                  <Tooltip formatter={(v: number) => pct(v)} labelFormatter={(l) => l} />
                  <Line type="monotone" dataKey="equity_pct" name="봇" stroke={cssVar("--chart")} strokeWidth={2} dot={false} isAnimationActive={false} />
                  <Line type="monotone" dataKey="spy_pct" name="SPY 보유 시" stroke={cssVar("--muted")} strokeDasharray="4 3" dot={false} isAnimationActive={false} />
                </LineChart>
              </ResponsiveContainer>
            </div>
          </>
        )}
      </div>
    </>
  );
}

function PositionRows({ positions, empty }: { positions: Position[]; empty: string }) {
  return (
    <div className="panel rows">
      {positions.length === 0 && <p className="muted" style={{ margin: 0 }}>{empty}</p>}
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

/** C50: the 한투 모의투자 account, read only. Hidden where the API is not there (static learning-file site). */
function KisMockPanel() {
  const { data, error } = useLoad(() => api.get<KisMock>("/kis-mock"));
  if (error || !data) return null;
  return (
    <>
      <h2>한투 모의투자 계좌 <span className="muted" style={{ fontSize: 13, fontWeight: 400 }}>읽기 전용</span></h2>
      {!data.configured ? (
        <div className="panel"><p className="muted" style={{ margin: 0 }}>모의투자 계좌가 연결되지 않았어요. 서버에 STOCKBOT_KIS_MOCK_APP_KEY · APP_SECRET · ACCOUNT를 넣으면 보여요.</p></div>
      ) : data.error ? (
        <div className="panel"><p className="error" style={{ margin: 0 }}>계좌를 읽지 못했어요: {data.error}</p></div>
      ) : (
        <>
          <p className="muted num" style={{ margin: "0 0 8px" }}>총 {usd(data.equity ?? 0)} · 달러 현금 {usd(data.cash ?? 0)}</p>
          <PositionRows positions={data.positions ?? []} empty="모의투자 계좌에 보유 종목이 없어요." />
        </>
      )}
    </>
  );
}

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

      <PerfPanel fallback={dash.equity_curve} />

      <h2>보유 종목 <span className="muted" style={{ fontSize: 13, fontWeight: 400 }}>{dash.mode.broker === "real" ? "실계좌 (봇 몫)" : "봇 모의 장부"}</span></h2>
      <PositionRows positions={dash.positions} empty="지금은 현금만 들고 있어요." />

      <KisMockPanel />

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
