import { useStore } from "../store/useStore";
import { api, post } from "./api";
import { play } from "./sound";
import type { Account, AgentResult, Candle, CycleSummary, Instrument, Kpis, Mt5Deal, Mt5Health, Mt5LogRow, Mt5Position, SessionInfo, TraderLogRow } from "./types";

const S = () => useStore.getState();

/** Load the full desk snapshot (called on boot and after reconnects). */
export async function loadState(): Promise<void> {
  const d = await api<Record<string, unknown>>("/api/state");
  const instruments = d.instruments as Instrument[];
  S().set({
    mode: d.mode as string, dataSource: d.data_source as string, execution: d.execution as string,
    banner: (d.banner as string) ?? null, analystMode: d.analyst_mode as string, model: d.model as string,
    kpis: d.kpis as Kpis, positions: d.positions as never[], equity: d.equity_curve as never[],
    session: d.session as SessionInfo, rules: d.rules as never, params: d.params as never,
    mt5: d.mt5 as Mt5Health, confirmPhrase: d.confirm_phrase as string, mt5ModeEnv: d.mt5_mode_env as string,
    lastCycle: d.last_cycle as never, instruments, exchanges: d.exchanges as never, prices: d.prices as never, symbols: d.symbols as never, tests: d.tests as never,
    accounts: d.accounts as Account[], strategies: d.strategies as never, strategyList: (d.strategy_list ?? []) as never, defaultStrategy: (d.default_strategy ?? "trend") as string,
    instrument: instruments.includes(S().instrument) ? S().instrument : instruments[0],
    mt5Positions: ((d.mt5_sync as { positions: Mt5Position[] })?.positions ?? []),
    mt5Deals: ((d.mt5_sync as { deals: Mt5Deal[] })?.deals ?? []),
  });
}

export async function loadCandles(instrument: Instrument): Promise<void> {
  const d = await api<{ candles: Candle[]; last_cycle: CycleSummary | null; message?: string }>(`/api/candles?instrument=${instrument}&n=500`);
  S().set({ candles: { ...S().candles, [instrument]: d.candles } });
}

export async function loadMt5Log(): Promise<void> {
  const d = await api<{ log: Mt5LogRow[] }>("/api/mt5/log?limit=80");
  S().set({ mt5Log: d.log });
}

export async function loadAccounts(): Promise<void> {
  const d = await api<{ accounts: Account[]; log: TraderLogRow[] }>("/api/accounts");
  S().set({ accounts: d.accounts, traderLog: d.log });
}

/** Trade on another account. Coins need exchange prices, so leaving MetaTrader or synthetic prices picks Binance. */
export async function chooseAccount(id: string): Promise<void> {
  const s = S();
  const real = s.exchanges.some((x) => x.id === s.dataSource);
  const r = await post<{ ok: boolean; message?: string }>("/api/mode", { execution: id, ...(id === "paper" && !real ? { data_source: "binance" } : {}) });
  const label = s.accounts.find((a) => a.id === id)?.label ?? id;
  s.pushToast(r.ok ? { level: "success", title: label, message: "The desk now trades on this account." } : { level: "warning", title: `${label} not selected`, message: r.message ?? "" });
  await Promise.all([loadState(), loadAccounts()]);
}

type Msg = { type: string; data: any; ts: number };

function handle(msg: Msg): void {
  const s = S();
  const d = msg.data;
  switch (msg.type) {
    case "agent":
      s.onAgent(d as AgentResult);
      if ((d as AgentResult).status === "veto") play("veto");
      break;
    case "cycle_end": {
      const c = d as CycleSummary;
      const prev = s.lastCycle[c.instrument];
      if (c.setup || !prev) s.set({ lastCycle: { ...s.lastCycle, [c.instrument]: c } });
      else s.set({ lastCycle: { ...s.lastCycle, [c.instrument]: { ...prev, levels: c.levels } } });
      break;
    }
    case "market": {
      Object.entries(d.candles as Record<Instrument, Candle>).forEach(([i, c]) => s.appendCandle(i as Instrument, c));
      const eq = [...s.equity, d.equity_point].slice(-800);
      s.set({ kpis: d.kpis, positions: d.positions, session: d.session, mode: d.mode, equity: eq });
      break;
    }
    case "toast":
      s.pushToast(d);
      break;
    case "trade_placed":
      play("trade");
      if (d.venue === "mt5") s.set({ mt5Pulse: s.mt5Pulse + 1 });
      break;
    case "position_event":
      if (d.type === "tp1" || d.type === "tp2") {
        s.set({ confettiKey: s.confettiKey + 1 });
        play("tp");
      }
      break;
    case "mt5_status":
      s.set({ mt5: d as Mt5Health, mode: d.mode });
      break;
    case "mt5_sync":
      s.set({ mt5Positions: d.positions, mt5Deals: d.deals });
      break;
    case "mt5_log":
      s.set({ mt5Log: [d as Mt5LogRow, ...s.mt5Log].slice(0, 120) });
      if ((d as Mt5LogRow).kind === "order_filled") s.set({ mt5Pulse: s.mt5Pulse + 1 });
      break;
    case "mode":
      s.set({ mode: d.mode, dataSource: d.data_source, execution: d.execution, banner: null, accounts: d.accounts, strategies: d.strategies });
      if (d.data_source !== s.dataSource) {
        // another market: drop the old one's prices, levels and setups
        const instrument = d.instruments.includes(s.instrument) ? s.instrument : d.instruments[0];
        s.set({ instruments: d.instruments, instrument, candles: {}, prices: {}, lastCycle: {} });
        loadCandles(instrument).catch(() => undefined);
      }
      break;
    case "banner":
      s.set({ banner: d.text });
      break;
    case "settings":
      s.set({ rules: d.rules, params: d.params });
      break;
    case "symbols":
      s.set({ symbols: d.symbols, strategies: d.strategies });
      break;
    case "tests":
      s.set({ tests: { ...s.tests, ...d } });
      break;
    case "accounts":
      s.set({ accounts: d });
      break;
    case "trader_log":
      s.set({ traderLog: [d as TraderLogRow, ...s.traderLog].slice(0, 200) });
      break;
    case "kill_switch":
      play("kill");
      s.set({ kpis: s.kpis ? { ...s.kpis, kill_switch: d.engaged } : s.kpis });
      break;
    case "backtest_progress":
      s.set({ backtestProgress: d.progress });
      break;
    default:
      break;
  }
}

/** Connect to /ws with exponential-backoff reconnects. */
export function connectLive(): () => void {
  let ws: WebSocket | null = null;
  let retry = 0;
  let closed = false;
  let ping: number | undefined;
  const open = () => {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.onopen = () => {
      if (retry > 0) S().pushToast({ level: "success", title: "Reconnected", message: "Live agent stream restored." });
      retry = 0;
      S().set({ wsConnected: true });
      loadState().catch(() => undefined);
      ping = window.setInterval(() => ws?.readyState === 1 && ws.send("ping"), 20000);
    };
    ws.onmessage = (e) => {
      try {
        handle(JSON.parse(e.data));
      } catch {
        /* ignore malformed frames */
      }
    };
    ws.onclose = () => {
      window.clearInterval(ping);
      S().set({ wsConnected: false });
      if (closed) return;
      if (retry === 1) S().pushToast({ level: "warning", title: "Live stream lost", message: "Reconnecting to the agent desk..." });
      retry += 1;
      window.setTimeout(open, Math.min(8000, 500 * 2 ** retry));
    };
  };
  open();
  return () => {
    closed = true;
    ws?.close();
  };
}
