import { useState } from "react";
import { useStore } from "../store/useStore";
import { Glass } from "../components/Glass";
import { post, put } from "../lib/api";
import type { BacktestResult, Instrument, Params, Rules, SymbolSettings, SymbolTest } from "../lib/types";
import { useT } from "../lib/i18n";

type Field = { kind: "rules"; k: keyof Rules; label: string; step: number } | { kind: "params"; k: keyof Params; label: string; step: number };

const COMMON: Field[] = [
  { kind: "rules", k: "risk_per_trade_pct", label: "Risk per trade %", step: 0.1 },
  { kind: "rules", k: "min_confidence", label: "Minimum confidence", step: 1 },
  { kind: "rules", k: "min_rr", label: "Minimum RR (1:x)", step: 0.1 },
  { kind: "rules", k: "max_cost_r", label: "Max trading cost (share of risk)", step: 0.05 },
  { kind: "params", k: "displacement_mult", label: "Displacement × avg body", step: 0.1 },
  { kind: "params", k: "tp1_rr", label: "TP1 RR", step: 0.1 },
];
const GOLD: Field[] = [
  { kind: "params", k: "xau_min_depth_pips", label: "Min sweep depth (pips)", step: 1 },
  { kind: "params", k: "xau_max_depth_pips", label: "Max sweep depth (pips)", step: 1 },
  { kind: "params", k: "xau_sl_buffer_pips", label: "SL buffer (pips)", step: 1 },
];
const COIN: Field[] = [
  { kind: "params", k: "btc_min_depth_pct", label: "Min sweep depth (%)", step: 0.05 },
  { kind: "params", k: "btc_max_depth_pct", label: "Max sweep depth (%)", step: 0.05 },
  { kind: "params", k: "btc_sl_buffer_pct", label: "SL buffer (%)", step: 0.05 },
];
const TREND: Field[] = [
  { kind: "params", k: "trend_days", label: "Breakout days", step: 1 },
  { kind: "params", k: "trend_atr_mult", label: "Stop distance (× average daily range)", step: 0.5 },
  { kind: "rules", k: "risk_per_trade_pct", label: "Risk per trade %", step: 0.1 },
  { kind: "rules", k: "max_cost_r", label: "Max trading cost (share of risk)", step: 0.05 },
];
const EMPTY: SymbolSettings = { enabled: true, rules: {}, params: {} };
const MIN_TRADES = 30; // fewer than this says little either way
const TEST_DAYS = 60;

const saveSymbol = async (i: Instrument, s: SymbolSettings): Promise<string[]> => {
  const r = await put<{ ok: boolean; errors: string[] }>(`/api/symbols/${i}`, s);
  if (!r.ok) useStore.getState().pushToast({ level: "warning", title: `${i} not saved`, message: r.errors.join(" ") });
  return r.errors;
};

/** The settings a symbol really trades with: its own values on top of the shared ones. */
function useEffective(i: Instrument) {
  const { rules, params, symbols } = useStore();
  const own = symbols[i] ?? EMPTY;
  return { own, rules: { ...rules, ...own.rules } as Rules, params: { ...params, ...own.params } as Params };
}

const same = (a: object, b: object) => {
  const x = a as Record<string, unknown>;
  const y = b as Record<string, unknown>;
  return Object.keys(y).every((k) => JSON.stringify(x[k]) === JSON.stringify(y[k]));
};

function Verdict({ test, current }: { test?: SymbolTest; current: boolean }) {
  const t = useT();
  if (!test) return <span className="text-slate-500">{t("Not tested")}</span>;
  if (!current) return <span className="text-amber-200">{t("Settings changed: test again")}</span>;
  if (test.trades < MIN_TRADES) return <span className="text-slate-300">{t("Too few trades to judge")}</span>;
  return test.return_pct > 0 ? <span className="text-profit">{t("Made money")}</span> : <span className="text-loss">{t("Lost money")}</span>;
}

function Editor({ instrument, onClose }: { instrument: Instrument; onClose: () => void }) {
  const t = useT();
  const { rules, params, symbols } = useStore();
  const own = symbols[instrument] ?? EMPTY;
  const shared = { rules: rules!, params: params! };
  const [draft, setDraft] = useState<SymbolSettings>(own);
  const [errors, setErrors] = useState<string[]>([]);
  const usual = useStore((s) => s.exchanges.some((x) => x.id === s.dataSource)) ? "trend" : "sweep"; // coins can use either
  const { strategyList, defaultStrategy } = useStore();
  const strategy = usual === "trend" ? draft.strategy ?? defaultStrategy : "sweep";
  const plugin = strategy !== "trend" && strategy !== "sweep";
  const fields = plugin ? [] : strategy === "trend" ? TREND : [...COMMON, ...(instrument === "XAUUSD" ? GOLD : COIN)];
  const value = (f: Field) => (f.kind === "rules" ? draft.rules[f.k] ?? shared.rules[f.k] : draft.params[f.k] ?? shared.params[f.k]) as number;
  const change = (f: Field, v: number) => {
    const group: Record<string, number> = { ...draft[f.kind] };
    if (v === (shared[f.kind] as unknown as Record<string, number>)[f.k]) delete group[f.k];
    else group[f.k] = v;
    setDraft({ ...draft, [f.kind]: group });
  };
  const save = async (next: SymbolSettings) => {
    const e = await saveSymbol(instrument, next).catch(() => ["failed"]);
    setErrors(e);
    if (!e.length) onClose();
  };
  return (
    <div className="mt-2 rounded-xl border border-violet-neon/25 bg-black/30 p-3" data-testid={`editor-${instrument}`}>
      {usual === "trend" && (
        <label className="mb-3 block text-[11.5px] text-slate-400">{t("Strategy")}
          <select className="input mt-1 py-1.5" value={strategy} onChange={(e) => setDraft({ ...draft, strategy: e.target.value === defaultStrategy ? undefined : e.target.value })}>
            <option value="trend">{t("Daily trend (buy only)")}</option>
            <option value="sweep">{t("5-minute sweep (lost money in tests)")}</option>
            {strategyList.filter((x) => x.id !== "trend" && x.id !== "sweep").map((x) => <option key={x.id} value={x.id}>{t(x.label)}</option>)}
          </select>
        </label>
      )}
      {plugin && <p className="text-[11.5px] text-slate-400">{t("Trades its own simulated account with its own risk limits, never a broker. The daily trend does not trade this coin meanwhile.")}</p>}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-3">
        {fields.map((f) => {
          const isOwn = f.k in draft[f.kind];
          return (
            <label key={f.k} className="text-[11.5px] text-slate-400">
              <span className="flex justify-between">{t(f.label)}{isOwn && <span className="text-violet-200">{t("own value")}</span>}</span>
              <input type="number" step={f.step} className="input mt-1 py-1.5" value={value(f)} onChange={(e) => change(f, Number(e.target.value))} />
            </label>
          );
        })}
      </div>
      {errors.map((e) => <p key={e} className="mt-2 text-xs text-rose-200">{e}</p>)}
      <div className="mt-3 flex gap-2">
        <button className="btn-primary px-3 py-1.5 text-xs" onClick={() => void save(draft)}>{t("Save for")} {instrument}</button>
        <button className="btn-ghost px-3 py-1.5 text-xs" onClick={() => void save({ ...EMPTY, enabled: draft.enabled })}>{t("Use shared settings")}</button>
        <button className="btn-ghost px-3 py-1.5 text-xs" onClick={onClose}>{t("Cancel")}</button>
      </div>
    </div>
  );
}

function Row({ instrument, testing, busy, onTest }: { instrument: Instrument; testing: boolean; busy: boolean; onTest: () => void }) {
  const t = useT();
  const { own, rules, params } = useEffective(instrument);
  const test = useStore((s) => s.tests[instrument]);
  const [open, setOpen] = useState(false);
  const custom = Object.keys(own.rules).length + Object.keys(own.params).length;
  const gold = instrument === "XAUUSD";
  const strategy = useStore((s) => s.strategies[instrument] ?? "sweep");
  const label = useStore((s) => s.strategyList.find((x) => x.id === strategy)?.label ?? strategy);
  const trend = strategy === "trend";
  const plugin = !trend && strategy !== "sweep";
  const holding = useStore((s) => s.positions.some((p) => "entry_price" in p && p.instrument === instrument));
  const current = !!test && (test.strategy ?? "sweep") === strategy && same(test.rules, rules) && same(test.params, params);
  return (
    <div className="border-t border-white/[0.06] py-2.5" data-testid={`row-${instrument}`}>
      <div className="grid grid-cols-[96px_minmax(0,1.5fr)_minmax(0,1fr)_auto] items-center gap-3 text-xs">
        <button role="switch" aria-checked={own.enabled} aria-label={`${instrument} ${t("trading")}`} onClick={() => void saveSymbol(instrument, { ...own, enabled: !own.enabled }).catch(() => undefined)} className="text-left">
          <div className="font-display text-sm font-semibold text-white">{instrument}</div>
          <div className={own.enabled ? "text-profit" : "text-slate-500"}>● {t(own.enabled ? "Trading on" : "Trading off")}{holding ? ` · ${t("holding")}` : ""}</div>
        </button>
        <div className="text-slate-300">
          <div>{t(plugin ? label : trend ? "Daily trend · buy only" : "Liquidity sweep · 5M")} <span className={custom ? "text-violet-200" : "text-slate-500"}>· {custom ? `${custom} ${t("own settings")}` : t("shared settings")}</span></div>
          <div className="num mt-0.5 text-[11px] text-slate-400">
            {plugin ? t("own simulated account and limits") : trend ? <>{t("close above the")} {params.trend_days}{t("-day high")} · {t("stop")} {params.trend_atr_mult}× {t("daily range")} · {t("risk")} {rules.risk_per_trade_pct}%</> : <>{t("sweep")} {gold ? `${params.xau_min_depth_pips}–${params.xau_max_depth_pips} pips` : `${params.btc_min_depth_pct}–${params.btc_max_depth_pct}%`} · TP1 1:{params.tp1_rr} · {t("confidence")} ≥ {rules.min_confidence} · {t("risk")} {rules.risk_per_trade_pct}%</>}
          </div>
        </div>
        <div>
          <Verdict test={test} current={current} />
          {test && <div className="num text-[11px] text-slate-400">{test.return_pct > 0 ? "+" : ""}{test.return_pct}% · {test.trades} {t("trades")} · {test.days}d · {test.source}</div>}
        </div>
        <div className="flex gap-1.5">
          <button className="btn-ghost px-2.5 py-1.5 text-xs" disabled={busy} onClick={onTest}>{testing ? t("Testing…") : t("Test")}</button>
          <button className="btn-ghost px-2.5 py-1.5 text-xs" onClick={() => setOpen(!open)}>{t(open ? "Close" : "Edit")}</button>
        </div>
      </div>
      {open && <Editor instrument={instrument} onClose={() => setOpen(false)} />}
    </div>
  );
}

/** Which strategy each symbol trades, with what settings, and how it did on real prices. */
export function StrategyView() {
  const t = useT();
  const { instruments, dataSource, rules, params, setView, exchanges, strategies } = useStore();
  const [testing, setTesting] = useState<Instrument | null>(null);
  const [batch, setBatch] = useState(false);
  // Kraken has too little history to test on, so its coins use Binance prices
  const source = dataSource === "demo" ? null : dataSource === "kraken" ? "binance" : dataSource;
  const run = async (i: Instrument): Promise<boolean> => {
    setTesting(i);
    try {
      const r = await post<BacktestResult & { ok: boolean; message?: string }>("/api/backtest", { instrument: i, days: TEST_DAYS, source });
      if (!r.ok) useStore.getState().pushToast({ level: "warning", title: `${i}: ${t("Backtest not run")}`, message: r.message ?? "" });
      return true;
    } catch {
      return false; // toast shown by api()
    } finally {
      setTesting(null);
    }
  };
  const runAll = async () => {
    setBatch(true);
    for (const i of instruments) if (!(await run(i))) break;
    setBatch(false);
  };
  if (!rules || !params) return <div className="skeleton h-80 rounded-2xl" />;
  const trend = instruments.some((i) => strategies[i] === "trend");
  const market = exchanges.find((x) => x.id === dataSource)?.label ?? (dataSource === "mt5" ? "MT5" : t("Demo (synthetic)"));
  return (
    <div className="h-full space-y-3 overflow-y-auto pb-2">
      <Glass className="p-4" title={t("How the desk trades")} glow="violet">
        {trend && (
          <div className="mt-3 grid gap-2 text-xs text-slate-300 md:grid-cols-4">
            <p><b className="text-white">1 · {t("New high")}</b><br />{t("Each day at 00:00 UTC, check whether the coin closed above its highest price of the last")} {params.trend_days} {t("days")}.</p>
            <p><b className="text-white">2 · {t("Buy")}</b><br />{t("Buy it, up to 12 hours later if the computer was off. The desk never sells short.")}</p>
            <p><b className="text-white">3 · {t("Stop follows")}</b><br />{t("The stop moves up with the price each day and never down. There is no profit target.")}</p>
            <p><b className="text-white">4 · AEGIS</b><br />{t("Block it if costs, spread, daily loss, free cash or open-trade limits fail.")}</p>
          </div>
        )}
        {!trend && <div className="mt-3 grid gap-2 text-xs text-slate-300 md:grid-cols-4">
          <p><b className="text-white">1 · {t("Level")}</b><br />{t("Mark where stop-losses gather: previous day, Asian range, 4H swings, equal highs and lows.")}</p>
          <p><b className="text-white">2 · {t("Sweep")}</b><br />{t("Price spikes through the level, then closes back inside with a strong candle.")}</p>
          <p><b className="text-white">3 · {t("Entry")}</b><br />{t("Trade the reversal, stop beyond the spike, first target at")} 1:{params.tp1_rr}.</p>
          <p><b className="text-white">4 · AEGIS</b><br />{t("Block it if the score, spread, costs, daily loss or open-trade limits fail.")}</p>
        </div>}
        <p className="mt-3 text-[11.5px] text-slate-400">
          {t("Account limits are always shared by all symbols:")} {t("max open trades")} {trend ? rules.trend_max_open : rules.max_open_trades} · {t("daily loss stop")} {rules.daily_drawdown_kill_pct}%.{" "}
          <button className="text-cyan-200 underline" onClick={() => setView("settings")}>{t("Edit shared settings")}</button>
        </p>
      </Glass>
      <Glass className="p-4" title={`${t("Strategy by symbol")} · ${market}`} right={
        <button className="btn-primary px-3 py-1.5 text-xs" disabled={!source || !!testing || batch} onClick={() => void runAll()}>{testing && batch ? `${t("Testing…")} ${testing}` : t("Test all symbols")}</button>}>
        <p className="mb-2 mt-2 text-[11.5px] text-amber-200/80">
          {source ? t(trend ? "Tests use up to 5 years of real daily prices, one coin at a time, with today's spread and fees. A good past result does not guarantee future profit." : "Tests use the last 60 days of real prices, with spread and fees. A good past result does not guarantee future profit.") : t("Choose real market data in Settings to test symbols. Synthetic prices contain planted wins.")}
        </p>
        {instruments.map((i) => <Row key={i} instrument={i} testing={testing === i} busy={!source || !!testing || batch} onTest={() => void run(i)} />)}
      </Glass>
    </div>
  );
}
