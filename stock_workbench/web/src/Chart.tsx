import { useEffect, useRef, useState } from 'react';
import { dispose, init, type KLineData } from 'klinecharts';
import type { Bar } from './domain';

export default function PriceChart({ bars }: { bars: Bar[] }) {
  const container = useRef<HTMLDivElement>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    const target = container.current;
    if (!target || !bars.length) return;
    let observer: ResizeObserver | undefined;
    try {
      const chart = init(target, {
        timezone: 'Asia/Shanghai', locale: 'zh-CN',
        styles: {
          grid: { horizontal: { color: '#20312e' }, vertical: { color: '#20312e' } },
          candle: { bar: { upColor: '#ef827d', downColor: '#64c6aa', noChangeColor: '#849c94', upBorderColor: '#ef827d', downBorderColor: '#64c6aa', upWickColor: '#ef827d', downWickColor: '#64c6aa' } },
          xAxis: { tickText: { color: '#91a69f' }, axisLine: { color: '#30443e' } },
          yAxis: { tickText: { color: '#91a69f' }, axisLine: { color: '#30443e' } },
        },
      });
      const data: KLineData[] = bars.filter(bar => [bar.open, bar.close, bar.high, bar.low].every(Number.isFinite))
        .map(bar => ({ timestamp: Date.parse(`${bar.date.slice(0, 10)}T15:00:00+08:00`), open: bar.open, close: bar.close, high: bar.high, low: bar.low, volume: bar.volume ?? 0 }))
        .filter(bar => Number.isFinite(bar.timestamp)).sort((a, b) => a.timestamp - b.timestamp);
      chart?.applyNewData(data);
      if (typeof ResizeObserver !== 'undefined') { observer = new ResizeObserver(() => chart?.resize()); observer.observe(target); }
      setError(false);
    } catch { setError(true); }
    return () => { observer?.disconnect(); dispose(target); };
  }, [bars]);
  if (!bars.length) return <div className="chart-empty"><span>行情尚未导入</span><p>导入含日期与开高低收的行情数据后，在这里查看日 K 线。</p></div>;
  return <><div ref={container} className="price-chart" role="img" aria-label="历史日 K 线，红色上涨，绿色下跌" />{error && <p role="status" className="muted">图表暂时无法显示，下方证据仍可查看。</p>}</>;
}
