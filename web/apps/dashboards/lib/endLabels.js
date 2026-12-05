// web/apps/dashboards/lib/endLabels.js
// ---------------------------------------------------------------------------
// OURS. The name and the last value of each series, written at the end of
// its line, so a line chart reads without a legend. One rule for every line
// chart of our dashboards (Benchmarks, Factsheets, the PDFs); the SPP Panel
// carries its own copy of the same arithmetic, tied to its scales.
//
// Annotations, not trace text: Plotly does not keep texts apart, and two
// series ending a point from each other would write one label over the
// other. Each label starts at its line's last value and the labels are then
// spread, in the order of the values, so neighbours sit a line of type
// apart. For that the y range has to be known, so it is fixed here and
// returned: the caller hands it to the axis.
// ---------------------------------------------------------------------------

/**
 * `lines`: Plotly scatter traces ({x, y, name, line.color, line.width});
 * a trace that carries `short` is labelled with it instead of its name.
 * Options:
 *   plotPx     height of the plotting area in pixels (chart height minus
 *              its top and bottom margins)
 *   value      (y) => text of a value
 *   size       type size of the labels
 *   charPx     width of a character in type sizes (monospace is wider)
 *   includeY   other values the y range must hold (rules, zero)
 *   boldOver   line width above which a label goes bold (the house's line)
 *   shift, pad pixels between the grid and the label, and after it
 *
 * Returns {annotations, yRange, xRange, margin}; margin is the room the
 * labels need on the right. Without lines (or without plotPx) everything
 * comes back empty and the chart keeps its own ranges.
 */
export function endLabels(lines, {
  plotPx, value, size = 11, charPx = 0.64, includeY = [], boldOver = Infinity, shift = 6, pad = 14,
} = {}) {
  const live = (lines || []).filter((d) => d.y?.length && d.y[d.y.length - 1] != null);
  if (!live.length || !(plotPx > 0)) return { annotations: [], yRange: undefined, xRange: undefined, margin: 0 };

  let lo = Infinity; let hi = -Infinity;
  live.forEach((d) => d.y.forEach((v) => { if (v != null) { if (v < lo) lo = v; if (v > hi) hi = v; } }));
  includeY.forEach((v) => { if (v != null) { lo = Math.min(lo, v); hi = Math.max(hi, v); } });
  const room = (hi - lo || Math.abs(hi) || 1) * 0.06;
  lo -= room; hi += room;
  const gap = (size * 1.3) / (plotPx / (hi - lo));

  const labels = live.map((d) => ({
    anchor: d.y[d.y.length - 1], color: d.line?.color,
    text: `${d.short || d.name}  ${value(d.y[d.y.length - 1])}`, bold: (d.line?.width || 0) > boldOver,
  })).sort((a, b) => b.anchor - a.anchor);
  // Top-down: each label at least a line of type under the one above;
  // bottom-up: the stack does not run past the floor.
  labels.forEach((l, i) => { l.y = i ? Math.min(l.anchor, labels[i - 1].y - gap) : l.anchor; });
  for (let i = labels.length - 1; i >= 0; i -= 1) {
    const floor = i === labels.length - 1 ? lo + gap / 2 : labels[i + 1].y + gap;
    labels[i].y = Math.max(labels[i].y, floor);
  }

  // The lines run to the edge of the grid; the labels sit just outside it.
  let x0 = null; let x1 = null;
  live.forEach((d) => {
    if (x0 == null || d.x[0] < x0) x0 = d.x[0];
    const last = d.x[d.x.length - 1];
    if (x1 == null || last > x1) x1 = last;
  });

  return {
    yRange: [lo, hi],
    xRange: x0 != null && x1 != null && x0 !== x1 ? [x0, x1] : undefined,
    margin: Math.round(Math.max(...labels.map((l) => l.text.length)) * size * charPx + shift + pad),
    annotations: labels.map((l) => ({
      xref: 'paper', x: 1, xanchor: 'left', xshift: shift, yref: 'y', y: l.y, yanchor: 'middle',
      align: 'left', text: l.text, showarrow: false,
      font: { color: l.color, size, weight: l.bold ? 700 : 400 },
    })),
  };
}

/** A number as the tables print it, with a suffix: 12.3% / 105 bps. */
export const labelValue = (digits, suffix = '', signed = false) => (v) => {
  const text = Math.abs(v).toLocaleString('es-PE', { minimumFractionDigits: digits, maximumFractionDigits: digits });
  const sign = v < 0 ? '-' : (signed && v > 0 ? '+' : '');
  return `${sign}${text}${suffix}`;
};
