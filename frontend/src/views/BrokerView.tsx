import { useEffect, useState } from "react";
import { useStore } from "../store/useStore";
import { Glass } from "../components/Glass";
import { post } from "../lib/api";
import { chooseAccount, loadAccounts } from "../lib/live";
import { dateTime, px, usd } from "../lib/format";
import type { Account } from "../lib/types";
import { useT } from "../lib/i18n";

const TONE: Record<string, string> = { filled: "text-emerald-300", order_filled: "text-emerald-300", connected: "text-cyan-200", failed: "text-rose-300", refused: "text-rose-300", disconnected: "text-rose-300" };

function Status({ a }: { a: Account }) {
  const t = useT();
  const [dot, text] = !a.configured ? ["bg-slate-500", "Not set up"] : a.connected ? ["bg-profit shadow-profit", "Connected"] : ["bg-loss shadow-loss", "Not connected"];
  return <span className="flex items-center gap-1.5 text-[11px] text-slate-200"><span className={`h-2.5 w-2.5 rounded-full ${dot}`} />{t(text)}</span>;
}

function Setup({ a }: { a: Account }) {
  const t = useT();
  return (
    <ol className="mt-2 list-decimal space-y-1 pl-4 text-[12px] text-slate-300">
      <li>{t(a.id === "alpaca" ? "Create a free account and switch it to Paper:" : "Sign in and choose Generate HMAC-SHA-256 Key:")} <a className="text-cyan-200 underline" href={a.signup} target="_blank" rel="noreferrer">{a.signup.replace("https://", "")}</a></li>
      <li>{t("Copy the key and the secret into the .env file:")}<div className="num mt-0.5 text-[11px] text-violet-200">{a.env.map((e) => <div key={e}>{e}=…</div>)}</div></li>
      <li>{t("Restart QUANT PILOT, then come back here.")}</li>
    </ol>
  );
}

function AccountCard({ a }: { a: Account }) {
  const t = useT();
  const [busy, setBusy] = useState("");
  const run = async (what: string, fn: () => Promise<unknown>) => {
    setBusy(what);
    try { await fn(); } catch { /* toast shown by api() */ } finally { setBusy(""); }
  };
  const test = async () => {
    const r = await post<{ ok: boolean; message: string }>(`/api/accounts/${a.id}/test-order`);
    useStore.getState().pushToast({ level: r.ok ? "success" : "warning", title: `${a.label}: ${t("test order")}`, message: r.message });
  };
  const outside = a.id !== "paper" && a.id !== "mt5";
  return (
    <Glass glow="none" className={`p-4 ${a.selected ? "border-cyan-neon/60 shadow-glow" : ""}`}>
      <div data-testid={`account-${a.id}`}>
        <div className="flex items-center justify-between gap-2">
          <div className="font-display text-base font-semibold text-white">{t(a.label)}</div>
          <Status a={a} />
        </div>
        <p className="mt-1 text-[12px] text-slate-400">{t(a.note)}</p>
        {a.account && (
          <div className="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 text-[12px]">
            {a.account.number && <><span className="text-slate-400">{t("Account")}</span><span className="num truncate text-right text-slate-100">{a.account.number}</span></>}
            <span className="text-slate-400">{t("Cash")}</span><span className="num text-right text-slate-100">{a.account.cash == null ? "—" : usd(a.account.cash)} {a.account.currency !== "USD" ? a.account.currency : ""}</span>
            {a.account.equity != null && <><span className="text-slate-400">{t("Equity")}</span><span className="num text-right text-slate-100">{usd(a.account.equity)}</span></>}
          </div>
        )}
        {!!a.coins.length && a.configured && <p className="mt-2 text-[11px] text-slate-400">{a.coins.map((c) => c.replace("USD", "")).join(" · ")}</p>}
        {!a.configured && outside ? <Setup a={a} /> : (!a.connected || a.id === "mt5") && a.message !== "Connected." && <p className="mt-2 text-[12px] text-amber-200">{t(a.message)}</p>}
        <div className="mt-3 flex flex-wrap gap-2">
          {a.selected
            ? <span className="chip border-cyan-neon/50 text-cyan-200">✓ {t("Trading here")}</span>
            : <button className="btn-primary px-3 py-1.5 text-xs" disabled={!a.connected || !!busy} onClick={() => void run("use", () => chooseAccount(a.id))}>{busy === "use" ? t("Switching…") : t("Trade here")}</button>}
          {a.id !== "paper" && a.configured && <button className="btn-ghost px-3 py-1.5 text-xs" disabled={!!busy} onClick={() => void run("check", async () => { await post(`/api/accounts/${a.id}/check`); await loadAccounts(); })}>{busy === "check" ? t("Checking…") : t("Check connection")}</button>}
          {outside && a.configured && <button className="btn-ghost px-3 py-1.5 text-xs" disabled={!a.connected || !!busy} onClick={() => void run("test", test)}>{busy === "test" ? t("Placing & closing…") : t("Send $20 test order")}</button>}
        </div>
      </div>
    </Glass>
  );
}

function TraderLog() {
  const t = useT();
  const { accounts, traderLog } = useStore();
  const [only, setOnly] = useState("all");
  const name = (id: string) => t(accounts.find((a) => a.id === id)?.label ?? id);
  const rows = traderLog.filter((r) => only === "all" || r.account === only);
  return (
    <Glass className="p-4" title={t("Trader log")} glow="none" right={
      <select aria-label={t("Show account")} className="input w-auto py-1 text-xs" value={only} onChange={(e) => setOnly(e.target.value)}>
        <option value="all">{t("All accounts")}</option>
        {accounts.map((a) => <option key={a.id} value={a.id}>{t(a.label)}</option>)}
      </select>}>
      {!rows.length && <p className="py-6 text-center text-sm text-slate-500">{t("Nothing yet. Every connection, order and close appears here.")}</p>}
      {!!rows.length && (
        <div className="mt-2 overflow-x-auto">
          <table className="w-full text-left text-[11.5px]" data-testid="trader-log">
            <thead className="text-slate-500"><tr>{["Time", "Account", "Event", "Symbol", "Side", "Quantity", "Price", "Order", "Details"].map((h) => <th key={h} className="py-1 pr-3 font-normal">{t(h)}</th>)}</tr></thead>
            <tbody>
              {rows.slice(0, 100).map((r) => (
                <tr key={`${r.account}-${r.id}`} className="border-t border-white/[0.05] align-top text-slate-300">
                  <td className="num whitespace-nowrap py-1.5 pr-3 text-slate-500">{dateTime(r.ts)}</td>
                  <td className="whitespace-nowrap py-1.5 pr-3">{name(r.account)}</td>
                  <td className={`py-1.5 pr-3 font-semibold ${TONE[r.kind] ?? "text-slate-300"}`}>{t(r.kind)}</td>
                  <td className="py-1.5 pr-3">{r.instrument}</td>
                  <td className={`py-1.5 pr-3 ${r.side === "BUY" ? "text-emerald-300" : "text-rose-300"}`}>{t(r.side)}</td>
                  <td className="num py-1.5 pr-3">{r.qty ?? ""}</td>
                  <td className="num py-1.5 pr-3">{r.price ? px(r.price, r.instrument) : ""}</td>
                  <td className="num max-w-[110px] truncate py-1.5 pr-3 text-slate-500" title={r.order_id}>{r.order_id}</td>
                  <td className="py-1.5 text-slate-400">{t(r.message)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Glass>
  );
}

/** Where the desk trades: the built-in paper account or a broker's, what is connected, and every order. */
export function BrokerView() {
  const t = useT();
  const accounts = useStore((s) => s.accounts);
  useEffect(() => { loadAccounts().catch(() => undefined); }, []);
  return (
    <div className="h-full space-y-3 overflow-y-auto pb-2">
      <Glass className="p-4" title={t("Trading account")} glow="violet">
        <p className="mt-2 text-[12px] text-slate-300">{t("Every account here uses play money, except a MetaTrader account you unlock for live trading yourself. The desk starts each account with $10,000 of its own to manage.")}</p>
        <p className="mt-1 text-[12px] text-amber-200/90">{t("Keep QUANT PILOT running: it watches the stops. While it is closed, nothing is sold; missed stops are handled at the next start.")}</p>
      </Glass>
      <div className="grid gap-3 md:grid-cols-2">{accounts.map((a) => <AccountCard key={a.id} a={a} />)}</div>
      <TraderLog />
    </div>
  );
}
