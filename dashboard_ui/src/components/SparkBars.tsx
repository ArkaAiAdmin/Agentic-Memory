import type { EmbeddingPoint } from '../api/types';

export interface BarDatum {
  label: string;
  value: number;
  tone?: 'default' | 'ok' | 'warn' | 'fail';
}

export function SparkBars({
  data,
  ariaLabel,
  height = 140,
}: {
  data: BarDatum[];
  ariaLabel: string;
  height?: number;
}) {
  if (data.length === 0) {
    return <p className="workspace-subtitle">No series data available.</p>;
  }
  const width = 460;
  const padX = 24;
  const padTop = 12;
  const padBottom = 26;
  const innerW = width - padX * 2;
  const innerH = height - padTop - padBottom;
  const maxVal = Math.max(1, ...data.map((d) => d.value));
  const step = innerW / data.length;
  const barW = Math.max(10, Math.min(48, step * 0.62));

  return (
    <svg
      className="chart-svg"
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label={ariaLabel}
    >
      <line x1={padX} y1={padTop + innerH} x2={width - padX} y2={padTop + innerH} className="chart-grid-line" />
      <line x1={padX} y1={padTop} x2={width - padX} y2={padTop} className="chart-grid-line" strokeDasharray="3 3" />
      {data.map((d, i) => {
        const bh = Math.max(2, (d.value / maxVal) * innerH);
        const x = padX + i * step + (step - barW) / 2;
        const y = padTop + innerH - bh;
        const toneCls = d.tone && d.tone !== 'default' ? `chart-bar ${d.tone}` : 'chart-bar';
        return (
          <g key={`${d.label}-${i}`}>
            <rect x={x} y={y} width={barW} height={bh} rx={3} className={toneCls}>
              <title>{`${d.label}: ${d.value}`}</title>
            </rect>
            <text x={x + barW / 2} y={y - 4} textAnchor="middle" className="chart-axis-text">
              {d.value}
            </text>
            <text x={x + barW / 2} y={height - 8} textAnchor="middle" className="chart-axis-text">
              {d.label.length > 10 ? `${d.label.slice(0, 9)}…` : d.label}
            </text>
          </g>
        );
      })}
    </svg>
  );
}

export function ScatterPlotSvg({
  points,
  onSelect,
  ariaLabel = '2D embeddings projection scatter plot',
}: {
  points: EmbeddingPoint[];
  onSelect?: (point: EmbeddingPoint) => void;
  ariaLabel?: string;
}) {
  if (points.length === 0) {
    return <p className="workspace-subtitle">No projected coordinates returned.</p>;
  }
  const width = 640;
  const height = 340;
  const pad = 28;
  const xs = points.map((p) => p.x);
  const ys = points.map((p) => p.y);
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs);
  const minY = Math.min(...ys);
  const maxY = Math.max(...ys);
  const rangeX = maxX - minX || 1;
  const rangeY = maxY - minY || 1;

  return (
    <svg
      className="chart-svg"
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label={ariaLabel}
    >
      <rect x={pad} y={pad} width={width - pad * 2} height={height - pad * 2} fill="none" className="chart-grid-line" />
      <line x1={width / 2} y1={pad} x2={width / 2} y2={height - pad} className="chart-grid-line" strokeDasharray="3 3" />
      <line x1={pad} y1={height / 2} x2={width - pad} y2={height / 2} className="chart-grid-line" strokeDasharray="3 3" />
      {points.map((pt) => {
        const cx = pad + ((pt.x - minX) / rangeX) * (width - pad * 2);
        const cy = height - pad - ((pt.y - minY) / rangeY) * (height - pad * 2);
        const label = pt.label || pt.id;
        return (
          <circle
            key={pt.id}
            cx={cx}
            cy={cy}
            r={5}
            className="scatter-dot"
            tabIndex={0}
            role="button"
            aria-label={`${label} (${pt.x.toFixed(2)}, ${pt.y.toFixed(2)})`}
            onClick={() => onSelect?.(pt)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                onSelect?.(pt);
              }
            }}
          >
            <title>{`${label} · (${pt.x.toFixed(3)}, ${pt.y.toFixed(3)})`}</title>
          </circle>
        );
      })}
    </svg>
  );
}
