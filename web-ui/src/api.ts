import { siteMode, staticCall } from "./site";

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  if (siteMode() === "static") {
    try {
      return staticCall(method, path) as T;
    } catch (e) {
      const err = e as Error & { status?: number };
      throw new ApiError(err.status ?? 400, err.message);
    }
  }
  const res = await fetch(`/api${path}`, {
    method,
    credentials: "same-origin",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (res.status === 401 && path !== "/login") {
    window.dispatchEvent(new Event("stockbot:logout"));
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new ApiError(res.status, (data as { detail?: string }).detail ?? `오류 ${res.status}`);
  return data as T;
}

export const api = {
  get: <T,>(p: string) => call<T>("GET", p),
  post: <T,>(p: string, b?: unknown) => call<T>("POST", p, b),
  patch: <T,>(p: string, b: unknown) => call<T>("PATCH", p, b),
};

export type Mode = {
  broker: "paper" | "real"; automation: "semi" | "auto"; paused: boolean; pause_reason: string | null;
  halted?: boolean; halt_reason?: string | null;  // /stop emergency halt (older state files lack it)
};
export type Position = { ticker: string; qty: number; avg_price: number; last_price: number; pnl_pct: number; value: number };
/** C50: the 한투 모의투자 account, read only (GET /api/kis-mock). */
export type KisMock = {
  configured: boolean; error?: string | null; positions?: Position[]; cash?: number | null; equity?: number | null; at?: string;
};
export type Dashboard = {
  equity: number; cash: number; peak_equity: number | null; drawdown_equity?: number | null; budget_usd: number; positions: Position[]; mode: Mode;
  pending_count: number; failing: string[]; cost: { spend: number; cap: number; state: string; unit?: string; day?: number; day_cap?: number; total?: number; total_cap?: number; locks?: string[] };
  equity_curve: { date: string; equity: number; spy: number | null }[];
  debate_value?: DebateValue;
};
/** Round-0 independent vote vs. the final decision, on graded debates (does rebuttal help?). */
export type DebateValue = {
  n: number; changed: number; debate_better: number; vote_better: number;
  vote_avg_ret: number | null; debate_avg_ret: number | null;
  equal_avg_ret?: number | null; equal_differs?: number;
};
export type DebateItem = {
  id: number; ticker: string; as_of: string; kind: string; direction: string | null; deadlock: boolean;
  persuading_team: string | null; summary: string; action: string | null;
};
export type Opinion = {
  seat_id: string; team: "chart" | "news"; round: number; action: string; confidence: number; rationale: string;
  valid: boolean; rebuy_price?: number | null; expected_drop_pct?: number | null;
  cards?: string[]; risks?: string[]; counters?: { target: string; card: string; counter: string }[];
  fail?: "provider" | "format" | null; error?: string | null;  // C49: why an invalid seat abstained
};
export type DebateDetail = {
  id: number; ticker: string; as_of: string; kind: string; rounds: Opinion[][]; direction: string | null;
  shares: Record<string, number>; deadlock: boolean; referee_summary: string;
  persuasion: { persuading_team: string | null; switched_seats: string[] };
  resolved: { action: string; rebuy_price?: number | null; switch_to?: string | null } | null;
  card_names?: Record<string, string>;  // Korean meaning of the cards this debate used (C47)
};
/** C48: return over a period (GET /api/perf), measured from the value at the period start. */
export type PerfStats = {
  start: string; end: string; partial: boolean; equity_start: number; equity_end: number;
  ret: number | null; spy_ret: number | null; mdd: number;
  curve: { date: string; equity: number; spy: number | null; equity_pct: number | null; spy_pct: number | null }[];
};
export type Perf = { label: string; stats: PerfStats | null };
/** /redebate (C45): may the latest session's empty debates run again now? (same check as Telegram) */
export type RedebateStatus = {
  session: string | null; empty: number | null; allowed: boolean; reason: string;
  running?: boolean; debated?: number;  // a post-close is debating right now / debates saved for that session
};
export type Approval = { id: number; ticker: string; side: string; qty: number; kind: string; reason: string; expires_at: string };
export type Cluster = {
  id: number; headline: string; tickers: string[]; tags: string[]; verification: "confirmed" | "unconfirmed" | "contradicted";
  independent_sources: number; severity: number; last_seen: string;
};
/** C53 card bot: its own paper balance, compared with the main bot from the same start. */
export type CardSummary = {
  started: string | null; start_equity: number | null;
  card: { cash: number; equity: number; return: number | null; positions: Position[] };
  main: { cash: number; equity: number; return: number | null };
  debates: number; compared: number; agree_rate: number | null;
  card_hits: number; card_graded: number; main_hits: number; main_graded: number;
  tokens_main: number | null; tokens_card: number | null; note: string;
};
export type CardBot = {
  summary: CardSummary; weights: Record<string, number>;
  curves: { card: { date: string; equity: number }[]; main: { date: string; equity: number }[] };
};
export type CardDebateItem = {
  id: number; ticker: string; as_of: string; kind: string; direction: string | null; deadlock: boolean;
  main_id: number | null; main_direction: string | null; agree: boolean | null; ret: number | null;
};
export type CardPlay = { id: string; card: string; sign: "+" | "-"; power: number; term: "short" | "mid" };
export type CardOpinion = {
  seat_id: string; team: "chart" | "news"; round: number; valid: boolean; action: string; confidence: number;
  plays: CardPlay[]; chains: string[][]; replies: { to: string; rel: string; card: string | null }[];
  fail?: string | null; error?: string | null;
};
export type GraphNode = {
  id: string; kind: "seat" | "card"; round: number; seat: string; team: string;
  action?: string; confidence?: number; card?: string; sign?: string; power?: number; term?: string;
};
export type GraphEdge = { src: string; dst: string; kind: "plays" | "chain" | "reply" | "carry"; rel?: string; card?: string };
export type CardDebate = {
  id: number; ticker: string; as_of: string; direction: string | null; deadlock: boolean;
  card_rounds: CardOpinion[][]; graph: { nodes: GraphNode[]; edges: GraphEdge[] };
  calls: number | null; output_tokens: number | null; explanation: string;
  main: { id: number; direction: string | null } | null; card_names: Record<string, string>;
};
/** C51: one line per important news cluster, kept after the raw news is forgotten (7 days). */
export type NewsMemo = {
  id: number; headline: string; tickers: string[]; tags: string[]; severity: number;
  verification: "confirmed" | "unconfirmed" | "contradicted"; sources: number; first_seen: string; last_seen: string;
};
/** C54: one news story x one holding that could open an emergency debate, graded afterwards. */
export type UrgencyRow = {
  id: number; ticker: string; headline: string; tags: string[]; severity: number; named: boolean;
  priority: number; eligible: boolean; debate_id: number | null; action: string | null; news_at: string;
  session: string | null; move: number | null; typical: number | null; urgent: boolean | null; effect: number | null;
};
export type Urgency = {
  session: string; used: number; max: number; threshold: number; today: UrgencyRow[]; recent: UrgencyRow[];
  stats: { debated: number; hits: number; false_alarms: number; missed: number; quiet: number };
  weights: Record<string, number>; tag_names: Record<string, string>;
};
