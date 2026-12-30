// web/apps/dashboards/app/factsheets/blocks.js
// ---------------------------------------------------------------------------
// The shapes a factsheet block comes in (table, chart, stats, text,
// heading, error) drawn on screen, and the one function that turns a chart
// block into Plotly traces and layout. The PDF uses that same function
// with paper colors, so the sheet on screen and the sheet on paper are the
// same figures drawn twice.
//
// A block arrives already computed and formatted by /api/factsheets/render:
// nothing here knows which module a block came from.
// ---------------------------------------------------------------------------
'use client';

import dynamic from 'next/dynamic';
import { benchmarkInk, colorOf, GRAY_HEX } from '../../lib/spp';
import { endLabels, labelValue } from '../../lib/endLabels';
import { chartTheme } from '../../lib/theme';

const PlotlyChart = dynamic(() => import('../../components/PlotlyChart'), { ssr: false });

// Lines that are not an AFP (a benchmark, a single series): a fixed order
// of tones, the first one the brand's.
const SCREEN_EXTRA = ['#E83224', '#4C8DF6', '#E0A030', '#2DD4A0'];
// On paper a line that is not an AFP (a benchmark) goes dark: the AFPs keep
// the colors they have on screen, so the reader finds each one where the
// monitor taught them to look.
const PAPER_HOUSE = '#D02B1F';
const PAPER_EXTRA = ['#1f2933', '#3b6fb6', '#b07a1c'];

// Columns of the sheet's six-column grid each width takes, and the height
// of a chart on screen. The PDF reads the same widths.
export const SPANS = { third: 2, half: 3, two_thirds: 4, full: 6 };
export const WIDTH_LABELS = [['⅓', 'third'], ['½', 'half'], ['⅔', 'two_thirds'], ['Full', 'full']];
export const HEIGHT_LABELS = [['Short', 'short'], ['Normal', 'normal'], ['Tall', 'tall']];
const CHART_PX = { short: 240, normal: 340, tall: 460 };

// "PROFUTURO F3" names the AFP's fund: the color is the AFP's.
const afpName = (name) => String(name).replace(/ F\d$/, '');

/**
 * Plotly data and layout of a chart block. `paper`: white background and
 * print tones (the PDF); otherwise the live theme and the AFPs' own colors.
 *
 * A line chart carries the name and the last value of each series at the
 * end of its line (as the SPP Panel does), so it reads without a legend:
 * `plotPx` is the height of the plotting area, needed to keep neighbouring
 * labels a line of type apart; `compact` (a narrow block) thins the date
 * axis. The room the labels need on the right comes back as `labelMargin`.
 */
export function plotOf(block, { cfg, paper = false, plotPx = 0, compact = false, nticks = 0 } = {}) {
  const t = paper ? { muted: '#666666', text: '#222222' } : chartTheme();
  let extra = 0;
  const colorFor = (tr) => {
    // A benchmark in black (the text color on the dark theme); an AFP in its
    // own color; the house's own series (its alpha) in the house's.
    if (tr.benchmark) return benchmarkInk(paper);
    const c = colorOf(cfg, afpName(tr.name), true);
    if (c !== GRAY_HEX) return c;
    if (tr.house) {
      const own = colorOf(cfg, cfg?.house, true);
      return own !== GRAY_HEX ? own : (paper ? PAPER_HOUSE : SCREEN_EXTRA[0]);
    }
    return (paper ? PAPER_EXTRA : SCREEN_EXTRA)[extra++ % 3];
  };
  const width = paper ? 2.4 : 1.7;
  const data = (block.traces || []).map((tr) => (tr.type === 'histogram' ? {
    x: tr.x, type: 'histogram', nbinsx: 30, name: tr.name,
    marker: { color: paper ? '#b8c0ca' : 'rgba(128, 138, 152, 0.45)' },
    hovertemplate: `%{x}${block.x_suffix || ''}  ·  %{y}<extra></extra>`,
  } : {
    x: tr.x, y: tr.y, type: 'scatter', mode: 'lines', name: tr.name, short: tr.short,
    line: { color: colorFor(tr), width: tr.house ? width * 1.5 : width, dash: tr.dash || 'solid' },
    hovertemplate: `<b>${tr.name}</b>  %{y:,.2f}${block.y_suffix || ''}<extra></extra>`,
  }));

  const size = paper ? 20 : 10;
  const rules = block.rules || [];
  const shapes = rules.map((r) => {
    const line = r.now
      ? { color: paper ? PAPER_HOUSE : SCREEN_EXTRA[0], width: paper ? 3.5 : 2.4 }
      : { color: t.muted, width: r.strong ? (paper ? 2 : 1.4) : (paper ? 1.5 : 1), dash: r.strong ? 'solid' : 'dot' };
    return r.axis === 'x'
      ? { type: 'line', yref: 'paper', y0: 0, y1: 1, xref: 'x', x0: r.at, x1: r.at, line }
      : { type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y', y0: r.at, y1: r.at, line };
  });
  const annotations = rules.map((r) => {
    const font = { size: r.now ? size + 1 : size, color: r.now ? (paper ? PAPER_HOUSE : SCREEN_EXTRA[0]) : t.muted };
    if (r.axis !== 'x') {
      // On the left, over its rule: the right margin belongs to the labels
      // at the end of the lines.
      return { xref: 'paper', x: 0, xanchor: 'left', xshift: 4, yref: 'y', y: r.at, yanchor: 'bottom',
        text: r.label, showarrow: false, font };
    }
    return r.now
      ? { yref: 'paper', y: 0.9, xref: 'x', x: r.at, xanchor: 'left', xshift: 4, text: r.label, showarrow: false, font }
      : { yref: 'paper', y: 1, yanchor: 'bottom', xref: 'x', x: r.at, text: r.label, showarrow: false, font };
  });

  const histogram = data.some((d) => d.type === 'histogram');
  const layout = {
    hovermode: histogram ? 'closest' : 'x unified',
    showlegend: data.length > 1,
    bargap: 0.04,
    shapes, annotations,
    xaxis: { title: block.x_title, ticksuffix: block.x_suffix || '', hoverformat: histogram ? undefined : '%d %b %Y' },
    yaxis: { title: block.y_title, ticksuffix: block.y_suffix || '', zeroline: !!block.zero },
  };

  // ---- Labels at the end of the lines ---------------------------------------
  // The name and the last value of every series, also when the chart has a
  // single line or the block is narrow.
  const suffix = block.y_suffix || '';
  const labelled = endLabels(data.filter((d) => d.type === 'scatter'), {
    plotPx, value: labelValue(suffix.includes('bps') ? 0 : 2, suffix),
    size: paper ? 20 : 11, charPx: paper ? 0.56 : 0.64, boldOver: width,
    shift: paper ? 10 : 6, pad: paper ? 16 : 14,
    includeY: [...rules.filter((r) => r.axis !== 'x').map((r) => r.at), ...(block.zero ? [0] : [])],
  });
  const labelMargin = labelled.margin;
  if (labelled.annotations.length) {
    layout.yaxis.range = labelled.yRange;
    if (labelled.xRange) layout.xaxis.range = labelled.xRange;
    // Level date labels, fewer in a narrow block: tilted they eat the chart.
    layout.xaxis.tickangle = 0;
    if (compact) { layout.xaxis.nticks = 3; layout.xaxis.tickformat = '%b %y'; }
    else if (nticks) layout.xaxis.nticks = nticks;
    layout.showlegend = false;
    layout.annotations = [...annotations, ...labelled.annotations];
  }
  return { data, layout, labelMargin };
}

function Table({ block }) {
  return (
    <div className="table-wrap fs-table">
      <table>
        <thead><tr>
          {block.columns.map((c, i) => (
            <th key={i} className={c.align === 'left' ? 'fs-left' : undefined}>{c.label}</th>
          ))}
        </tr></thead>
        <tbody>
          {block.rows.map((r, i) => (
            <tr key={i} className={r.bold ? 'fs-bold' : undefined}>
              {r.cells.map((cell, j) => (
                <td key={j} className={block.columns[j]?.align === 'left' ? 'fs-left'
                  : `num ${cell === '-' ? 'dim' : (r.tones?.[j] || '')}`}>{cell}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function BlockView({ block, cfg, height = 'normal', width = 'full' }) {
  if (block.kind === 'heading') return <h2 className="fs-heading">{block.text}</h2>;
  let body = null;
  if (block.kind === 'error') body = <p className="fs-error">{block.error}</p>;
  else if (block.kind === 'text') body = <p className="fs-text">{block.text}</p>;
  else if (block.kind === 'table') body = <Table block={block} />;
  else if (block.kind === 'stats') {
    body = (
      <div className="fs-stats">
        {block.items.map((it) => (
          <div key={it.label} className="fs-stat">
            <div className="fs-stat-label">{it.label}</div>
            <div className={`fs-stat-value ${it.tone || ''}`}>{it.value}</div>
          </div>
        ))}
      </div>
    );
  } else if (block.kind === 'chart') {
    const px = CHART_PX[height] || CHART_PX.normal;
    const margin = { l: 58 + 7 * (block.y_suffix || '').length, t: 22, b: 46 };
    const { data, layout, labelMargin } = plotOf(block, {
      cfg, plotPx: px - margin.t - margin.b, compact: width === 'third',
      nticks: { half: 5, two_thirds: 7 }[width] || 0 });
    body = (
      <PlotlyChart data={data} style={{ width: '100%', height: px }}
        layout={{ ...layout, margin: { ...margin, r: Math.max(16, labelMargin) } }} />
    );
  }
  return (
    <section className="fs-block">
      <div className="fs-block-title">{block.title}</div>
      {block.subtitle && <div className="fs-block-sub">{block.subtitle}</div>}
      {body}
      {block.note && block.kind !== 'error' && <p className="fs-note">{block.note}</p>}
    </section>
  );
}
