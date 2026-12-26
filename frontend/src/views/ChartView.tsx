import { useEffect, useRef } from "react";
import { createChart, LineStyle, type IChartApi, type IPriceLine, type ISeriesApi, type UTCTimestamp, type SeriesMarker, type Time } from "lightweight-charts";
import { useStore } from "../store/useStore";
import { loadCandles } from "../lib/live";
import { Glass } from "../components/Glass";
import { SweepVisualizer } from "../components/SweepVisualizer";
import { priceDigits, px } from "../lib/format";
import { useT } from "../lib/i18n";

export function InstrumentTabs() {
  const instrument = useStore((s) => s.instrument);
  const set = useStore((s) => s.set);
  const last = useStore((s) => s.candles);
  const prices = useStore((s) => s.prices);
  const instruments = useStore((s) => s.instruments);
  return (
    <div className="flex flex-wrap gap-1.5 rounded-xl border border-white/[0.07] bg-black/20 p-1">
      {instruments.map((i) => {
        const price = last[i]?.[last[i]!.length - 1]?.close ?? prices[i];
        return (
          <button key={i} onClick={() => set({ instrument: i })} data-cursor="Switch"
            className={`rounded-lg px-3 py-1.5 text-left text-xs transition-colors ${instrument === i ? "bg-cyan-500/15 text-white shadow-glow" : "text-slate-400 hover:text-slate-200"}`}>
            <div className="font-display font-semibold">{i}</div>
            <div className="num text-[10.5px] opacity-80">{price ? px(price, i) : "…"}</div>
          </button>
        );
      })}
    </div>
  );
}

function LiveChart() {
  const el = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const series = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const lines = useRef<IPriceLine[]>([]);
  const timers = useRef<number[]>([]);
  const instrument = useStore((s) => s.instrument);
  const candles = useStore((s) => s.candles[s.instrument]);
  const cycle = useStore((s) => s.lastCycle[s.instrument]);
  const fitted = useRef<string>("");

  useEffect(() => {
    if (!el.current) return;
    const c = createChart(el.current, {
      autoSize: true,
      layout: { background: { color: "transparent" }, textColor: "#94a3b8", fontFamily: "JetBrains Mono", fontSize: 11 },
      grid: { vertLines: { color: "rgba(255,255,255,.035)" }, horzLines: { color: "rgba(255,255,255,.035)" } },
      rightPriceScale: { borderColor: "rgba(255,255,255,.08)" },
      timeScale: { borderColor: "rgba(255,255,255,.08)", timeVisible: true, secondsVisible: false },
      crosshair: { vertLine: { color: "rgba(251,146,60,.4)" }, horzLine: { color: "rgba(251,146,60,.4)" } },
    });
    series.current = c.addCandlestickSeries({
      upColor: "#10b981", downColor: "#f43f5e", wickUpColor: "#10b981", wickDownColor: "#f43f5e", borderVisible: false,
    });
    chart.current = c;
    return () => {
      timers.current.forEach(clearTimeout);
      c.remove();
      chart.current = null;
      series.current = null;
      lines.current = [];
    };
  }, []);

  useEffect(() => {
    loadCandles(instrument).catch(() => undefined);
    fitted.current = "";
  }, [instrument]);

  useEffect(() => {
    if (!series.current || !candles) return;
    series.current.setData(candles.map((c) => ({ time: c.time as UTCTimestamp, open: c.open, high: c.high, low: c.low, close: c.close })));
    if (candles.length && fitted.current !== instrument) {
      const precision = priceDigits(candles[candles.length - 1].close, instrument);
      series.current.applyOptions({ priceFormat: { type: "price", precision, minMove: 10 ** -precision } });
      chart.current?.timeScale().setVisibleLogicalRange({ from: candles.length - 140, to: candles.length + 8 });
      fitted.current = instrument;
    }
  }, [candles, instrument]);

  // levels + live setup ladder; the ladder slides in step by step like the visualizer
  useEffect(() => {
    const s = series.current;
    if (!s || !cycle) return;
    lines.current.forEach((l) => s.removePriceLine(l));
    lines.current = [];
    timers.current.forEach(clearTimeout);
    timers.current = [];
    cycle.levels.slice(-14).forEach((lv) => {
      lines.current.push(s.createPriceLine({ price: lv.price, color: lv.side === "high" ? "rgba(251,146,60,.55)" : "rgba(167,139,250,.55)",
        lineWidth: 1, lineStyle: LineStyle.Dotted, axisLabelVisible: false, title: lv.name }));
    });
    const st = cycle.setup;
    const markers: SeriesMarker<Time>[] = [];
    if (st && candles?.some((c) => c.time === st.confirm_time)) {
      if (st.strategy === "sweep") markers.push({ time: st.sweep_time as UTCTimestamp, position: st.direction === "SHORT" ? "aboveBar" : "belowBar", color: "#f472b6", shape: "circle", text: "SWEEP" });
      markers.push({ time: st.confirm_time as UTCTimestamp, position: st.direction === "SHORT" ? "aboveBar" : "belowBar", color: "#fbbf24",
        shape: st.direction === "SHORT" ? "arrowDown" : "arrowUp", text: `${st.direction} ${cycle.outcome === "taken" ? "✓" : cycle.outcome}` });
      const ladder = [
        { price: st.entry_price, color: "#fb923c", title: "ENTRY", style: LineStyle.Solid },
        { price: st.stop_loss, color: "#f43f5e", title: "SL", style: LineStyle.Dashed },
        { price: st.take_profit_1, color: "#10b981", title: "TP1", style: LineStyle.Dashed },
        { price: st.take_profit_2, color: "#34d399", title: "TP2", style: LineStyle.Dashed },
      ].filter((l) => l.price > 0); // trend trades have no targets
      ladder.forEach((l, i) => {
        timers.current.push(window.setTimeout(() => {
          if (!series.current) return;
          lines.current.push(series.current.createPriceLine({ price: l.price, color: l.color, lineWidth: 2, lineStyle: l.style, axisLabelVisible: true, title: l.title }));
        }, 350 * (i + 1)));
      });
    }
    s.setMarkers(markers);
  }, [cycle, candles?.length]);

  return <div ref={el} className="h-full w-full" data-testid="live-chart" />;
}

export function ChartView() {
  const t = useT();
  const cycle = useStore((s) => s.lastCycle[s.instrument]);
  const candles = useStore((s) => s.candles[s.instrument]);
  const dataSource = useStore((s) => s.dataSource);
  const strategy = useStore((s) => s.strategies[s.instrument] ?? "sweep");
  const trend = strategy === "trend";
  const exchange = useStore((s) => s.exchanges.find((x) => x.id === s.dataSource));
  return (
    <div className="flex h-full flex-col gap-3">
      <Glass className="flex min-h-[360px] flex-[1.15] flex-col p-3" glow="none">
        <div className="mb-2 flex items-center gap-3">
          <InstrumentTabs />
          <div className="text-xs text-slate-400">5M · {exchange ? `${exchange.label} · ${t("live prices")}` : t(dataSource === "mt5" ? "MT5 live data" : "synthetic replay with planted sweeps")} · {t(trend ? "dotted lines are the 20-day high and low" : strategy === "sweep" ? "dotted lines are mapped liquidity pools" : "the dotted line is the support of the last signal")}</div>
        </div>
        <div className="min-h-0 flex-1"><LiveChart /></div>
      </Glass>
      {strategy === "sweep" && <SweepVisualizer setup={cycle?.setup} candles={candles} height={270} />}
    </div>
  );
}
