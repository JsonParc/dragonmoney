import { useState } from "react";
import { Link } from "react-router-dom";
import { api, type DebateItem, type RedebateStatus } from "../api";
import { ACTION_KO, PinModal, Toast, useLoad } from "../components";

/** Same as Telegram /redebate: only offered when every debate of the latest session came back empty. */
function Redebate({ onDone }: { onDone: () => void }) {
  const { data, reload } = useLoad(() => api.get<RedebateStatus>("/redebate"));
  const [asking, setAsking] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  // not offered (static site, answered debates, after the open, ...); the result message stays visible
  if (!data?.allowed) return <Toast text={toast} />;
  return (
    <div className="panel">
      <strong>{data.session} 장 토론이 모두 비었어요</strong>
      <p className="muted" style={{ margin: "4px 0 8px" }}>
        AI가 답하지 못한 토론 {data.empty}건을 지우고, 다음 장이 열리기 전에 다시 토론할 수 있어요.
      </p>
      <button className="btn primary" onClick={() => setAsking(true)}>다시 토론하기</button>
      {asking && (
        <PinModal title="지난 장 다시 토론" onClose={() => setAsking(false)} onSubmit={async (pin) => {
          const r = await api.post<{ message: string }>("/redebate", { pin });
          setAsking(false);
          setToast(r.message);
          reload();
          onDone();
        }} />
      )}
      <Toast text={toast} />
    </div>
  );
}

export default function Debates() {
  const { data, error, reload } = useLoad(() => api.get<DebateItem[]>("/debates?limit=50"));
  return (
    <>
      <h1>토론 기록</h1>
      <p className="muted">차트팀과 뉴스팀이 종목마다 토론한 결과예요.</p>
      <Redebate onDone={reload} />
      {error && <p className="error">{error}</p>}
      <div className="panel rows">
        {data?.length === 0 && <p className="muted" style={{ margin: 0 }}>아직 토론이 없어요. 장 마감 후 첫 토론이 열립니다.</p>}
        {data?.map((d) => (
          <Link to={`/debates/${d.id}`} key={d.id} className="row" style={{ textDecoration: "none" }}>
            <div>
              <strong>{d.ticker}</strong> {d.kind === "emergency" && <span className="vb contradicted" style={{ textDecoration: "none" }}>긴급</span>}
              <div className="sub">{d.as_of}{d.persuading_team && ` · ${d.persuading_team === "chart" ? "차트팀" : "뉴스팀"}이 설득`}</div>
            </div>
            <span>{d.deadlock ? "교착" : d.action ? ACTION_KO[d.action] ?? d.action : "결정 없음"}</span>
          </Link>
        ))}
      </div>
    </>
  );
}
