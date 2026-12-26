import { useEffect, useRef, useState } from "react";
import { Wordmark } from "./Logo";
import { useStore } from "../store/useStore";
import { chooseAccount } from "../lib/live";
import { useT } from "../lib/i18n";

const MODE_STYLE: Record<string, string> = {
  DEMO: "border-cyan-neon/50 text-cyan-200 bg-cyan-500/10",
  PAPER: "border-violet-neon/50 text-violet-200 bg-violet-500/10",
  "BINANCE TESTNET": "border-warn/50 text-amber-200 bg-warn/10",
  "ALPACA PAPER": "border-warn/50 text-amber-200 bg-warn/10",
  "MT5 DEMO": "border-profit/60 text-emerald-200 bg-emerald-500/10",
  "MT5 LIVE": "border-loss text-white bg-loss/70 shadow-loss",
};

export function ModePill() {
  const mode = useStore((s) => s.mode);
  return (
    <span data-cursor="Mode" className={`chip font-mono tracking-widest ${MODE_STYLE[mode] ?? MODE_STYLE.DEMO}`}>
      <span className={`h-1.5 w-1.5 rounded-full ${mode === "MT5 LIVE" ? "bg-white animate-pulse" : "bg-current"}`} />
      {mode}
    </span>
  );
}

/** Session badge with a day/night arc: the sun travels across the UTC day. */
export function SessionBadge() {
  const t = useT();
  const s = useStore((st) => st.session);
  if (!s) return <div className="skeleton h-9 w-40 rounded-xl" />;
  const p = s.day_progress;
  const ang = Math.PI * (1 - p);
  const cx = 22 + Math.cos(ang) * 18;
  const cy = 22 - Math.sin(ang) * 14;
  const night = p < 0.25 || p > 0.875;
  const color = s.session === "LONDON" ? "#facc15" : s.session === "NEW_YORK" ? "#d97706" : s.session === "ASIAN" ? "#f59e0b" : "#64748b";
  return (
    <div data-cursor="Session" className="glass flex items-center gap-2 rounded-xl px-2.5 py-1">
      <svg width="44" height="26" viewBox="0 0 44 26" aria-hidden>
        <path d="M4 22 A18 14 0 0 1 40 22" fill="none" stroke="rgba(255,255,255,.15)" strokeDasharray="2 3" />
        <circle cx={cx} cy={cy} r="4" fill={night ? "#c7d2fe" : "#fcd34d"} style={{ filter: `drop-shadow(0 0 4px ${night ? "#a5b4fc" : "#fbbf24"})` }} />
        <line x1="2" x2="42" y1="22.5" y2="22.5" stroke="rgba(255,255,255,.2)" />
      </svg>
      <div className="leading-tight">
        <div className="text-[11px] font-semibold" style={{ color }}>{t(s.session.replace("_", " "))}</div>
        <div className="num text-[10px] text-slate-400">{s.utc} UTC · {s.ist} IST</div>
        {!!s.open_markets?.length && <div className="text-[10px] text-slate-500">{t("Open")}: {s.open_markets.join(" · ")}{s.open_markets.length > 1 && s.open_markets.includes("London") && s.open_markets.includes("New York") ? " ★" : ""}</div>}
      </div>
    </div>
  );
}

/** Which account the desk trades on: the built-in paper account or a broker's. */
function AccountPicker() {
  const t = useT();
  const { accounts, setView, view } = useStore();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => !box.current?.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    window.addEventListener("mousedown", away);
    window.addEventListener("keydown", esc);
    return () => { window.removeEventListener("mousedown", away); window.removeEventListener("keydown", esc); };
  }, [open]);
  const now = accounts.find((a) => a.selected);
  const pick = async (id: string) => {
    setBusy(true);
    try { await chooseAccount(id); setOpen(false); } catch { /* toast shown by api() */ } finally { setBusy(false); }
  };
  return (
    <div ref={box} className="relative" data-tour="account">
      <button aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(!open)} data-cursor="Open" className="btn-primary flex items-center gap-1.5 whitespace-nowrap px-3 py-1.5 text-xs">
        <span className={`h-2 w-2 rounded-full ${now?.connected ? "bg-emerald-300" : "bg-rose-400"}`} />{t(now?.label ?? "Trading account")} ▾
      </button>
      {open && (
        <div role="menu" className="absolute right-0 top-10 z-50 w-72 rounded-xl border border-white/10 bg-space-800 p-1.5 shadow-xl">
          <div className="label px-2 py-1">{t("Trade on")}</div>
          {accounts.map((a) => (
            <button key={a.id} role="menuitem" disabled={busy} onClick={() => (a.selected ? setOpen(false) : a.connected ? void pick(a.id) : (setView("broker"), setOpen(false)))}
              className={`flex w-full items-center gap-2 rounded-lg px-2 py-2 text-left text-xs hover:bg-white/[0.06] ${a.selected ? "text-white" : "text-slate-300"}`}>
              <span className={`h-2 w-2 flex-none rounded-full ${a.connected ? "bg-profit" : a.configured ? "bg-loss" : "bg-slate-500"}`} />
              <span className="flex-1">{t(a.label)}</span>
              <span className="text-[10.5px] text-slate-400">{a.selected ? `✓ ${t("in use")}` : t(a.connected ? "Connected" : a.configured ? "Not connected" : "Set up")}</span>
            </button>
          ))}
          <button role="menuitem" onClick={() => { setView("broker"); setOpen(false); }} aria-current={view === "broker"} className="mt-1 w-full border-t border-white/10 px-2 py-2 text-left text-xs text-cyan-200">{t("Broker connections and trader log")} →</button>
        </div>
      )}
    </div>
  );
}

export function TopBar() {
  const { beginner, sound, toggle, set, wsConnected, view, setView } = useStore();
  const { language, setLanguage } = useStore();
  const t = useT();
  return (
    <header className="relative z-40 flex h-14 items-center gap-3 border-b border-white/[0.06] bg-space-900/70 px-4 backdrop-blur-xl">
      <Wordmark compact />
      <div className="ml-2 hidden items-center gap-2 md:flex">
        <ModePill />
        <span title={t(wsConnected ? "Live stream connected" : "Reconnecting")} className={`h-2 w-2 rounded-full ${wsConnected ? "bg-profit shadow-profit" : "bg-warn animate-pulse"}`} />
      </div>
      <div className="mx-auto hidden lg:block"><SessionBadge /></div>
      <div className="ml-auto flex items-center gap-2">
        <AccountPicker />
        <button onClick={() => setView("broker")} data-cursor="Open" aria-pressed={view === "broker"} className={`btn-ghost px-2.5 py-1.5 text-xs ${view === "broker" ? "text-cyan-200 shadow-glow" : ""}`}>
          {t("Broker")}
        </button>
        <button onClick={() => setView("strategy")} data-cursor="Open" aria-pressed={view === "strategy"} className={`btn-ghost px-2.5 py-1.5 text-xs ${view === "strategy" ? "text-cyan-200 shadow-glow" : ""}`}>
          {t("Strategy")}
        </button>
        <button onClick={() => toggle("beginner")} data-cursor="Toggle" className="btn-ghost px-2.5 py-1.5 text-xs">
          <span className={beginner ? "text-cyan-200" : "text-slate-500"}>{t("Beginner")}</span>
          <span className="text-slate-600">/</span>
          <span className={!beginner ? "text-violet-200" : "text-slate-500"}>{t("Pro")}</span>
        </button>
        <button onClick={() => toggle("sound")} data-cursor={t(sound ? "Mute" : "Sound")} aria-label={t("Toggle sound")} className="btn-ghost px-2.5 py-1.5 text-xs">
          {sound ? "🔊" : "🔇"}
        </button>
        <button
          role="switch"
          aria-checked={language === "te"}
          aria-label={t(language === "te" ? "Switch language to English" : "Switch language to Telugu")}
          title={t("Language")}
          onClick={() => setLanguage(language === "te" ? "en" : "te")}
          className="btn-ghost flex items-center gap-1.5 px-2.5 py-1.5 text-xs"
        >
          <span className={language === "en" ? "text-cyan-200" : "text-slate-500"}>EN</span>
          <span className="text-slate-600">/</span>
          <span className={language === "te" ? "text-cyan-200" : "text-slate-500"}>తెలుగు</span>
        </button>
        <button onClick={() => set({ paletteOpen: true })} data-cursor="Search" className="btn-ghost hidden px-2.5 py-1.5 font-mono text-[11px] md:inline-flex">
          Ctrl K
        </button>
      </div>
    </header>
  );
}
