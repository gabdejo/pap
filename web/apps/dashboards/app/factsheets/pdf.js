// web/apps/dashboards/app/factsheets/pdf.js
// ---------------------------------------------------------------------------
// The factsheet as a PDF, built in the browser from the SAME rendered
// blocks the preview shows: tables with jspdf-autotable, charts rasterized
// by Plotly from plotOf() on a white background.
//
// Layout is the preview's: a grid of six columns where each block takes a
// third, a half, two thirds or the whole width, and consecutive blocks
// share a row while they fit (rowsOf, the rule the screen's CSS grid
// follows). A row that does not fit in what is left of the page starts
// the next one; a block alone in its row may run over several pages.
//
// jspdf, jspdf-autotable and Plotly load only when the button is pressed.
// jsPDF's base font is Latin-1: what it cannot print is replaced (latin1).
// ---------------------------------------------------------------------------
'use client';

import { fDate } from '../../lib/spp';
import { plotOf, SPANS } from './blocks';

const PX_PER_MM = 8.6;                     // 1600 px across the 186 mm of a portrait page
const CHART_MM = { short: 52, normal: 78, tall: 108 };
const GUTTER = 6;
const GREEN = [22, 140, 90];
const RED = [190, 40, 40];
const GRAY = [95, 95, 95];
const HOUSE_SHADE = [253, 238, 236];
const PT = 0.3528;                         // one point in millimetres

const latin1 = (t) => String(t ?? '')
  .replace(/−/g, '-').replace(/→/g, '->').replace(/σ/g, ' sd').replace(/[“”]/g, '"').replace(/[‘’]/g, "'")
  .replace(/[–—]/g, '-').replace(/…/g, '...').replace(/[^\x00-\xFF]/g, '?');

/** Blocks in the rows they print in: the six-column rule of the sheet. */
export function rowsOf(blocks) {
  const rows = [];
  let used = 0;
  blocks.forEach((b) => {
    const span = b.kind === 'heading' ? 6 : (SPANS[b.width] || 6);
    if (!rows.length || used + span > 6) { rows.push([]); used = 0; }
    rows[rows.length - 1].push({ ...b, span });
    used += span;
  });
  return rows;
}

function paperLayout(layout, { margin, widthMm }) {
  const font = { family: 'Helvetica, Arial, sans-serif', size: 22, color: '#222' };
  const axis = { gridcolor: '#e6e6e6', linecolor: '#cccccc', zerolinecolor: '#777', tickfont: font, titlefont: font };
  return {
    ...layout,
    paper_bgcolor: '#ffffff', plot_bgcolor: '#ffffff', font,
    margin,
    legend: { orientation: 'h', y: -0.2, font },
    // Level labels, as many as the width holds: Plotly tilts them when they
    // do not fit, and tilted they ran into the note under the chart.
    xaxis: { ...axis, tickangle: 0, nticks: Math.max(3, Math.round(widthMm / 24)), ...layout.xaxis },
    yaxis: { ...axis, ...layout.yaxis },
  };
}

// Type size of a table that has to fit `n` columns in `w` millimetres.
function tableType(b, w) {
  const n = b.columns.length;
  const first = Math.min(26, w * 0.24);
  const per = n > 1 ? (w - first) / (n - 1) : w;
  // A few columns in a narrow box (a composition next to a chart): the
  // figures must not break in two, so the type steps down instead.
  const size = n > 6 ? Math.max(4.2, Math.min(8, per * 0.6)) : (w < 110 ? 6.6 : 8);
  return { size, pad: size < 6 ? 0.8 : (size < 7 ? 1 : 1.3), first: n > 6 ? first : null };
}

/**
 * Builds and downloads the PDF. `sheet`: {name, team, settings};
 * `rendered`: the /api/factsheets/render response (each block with its
 * width and height); `cfg`: /api/spp/config.
 */
export async function downloadFactsheet({ sheet, rendered, cfg }) {
  const [{ jsPDF }, { default: autoTable }, Plotly] = await Promise.all([
    import('jspdf'), import('jspdf-autotable'), import('plotly.js-dist-min'),
  ]);
  const orientation = sheet.settings?.orientation === 'landscape' ? 'landscape' : 'portrait';
  const doc = new jsPDF({ orientation, unit: 'mm', format: 'a4' });
  const W = doc.internal.pageSize.getWidth();
  const H = doc.internal.pageSize.getHeight();
  const M = 12;
  const TOP = 16;
  const BOTTOM = H - 14;
  const inner = W - 2 * M;
  const unit = (inner + GUTTER) / 6;
  let y = 18;

  const lines = (text, size, w) => {
    doc.setFont('helvetica', 'normal'); doc.setFontSize(size);
    return doc.splitTextToSize(latin1(text), w);
  };
  const step = (size) => size * 0.42;

  // Text in a box; `flow` lets it continue on the next page (only a block
  // alone in its row does). Returns the y after it.
  const write = (text, box, at, { size, style = 'normal', color = [30, 30, 30], gap = 1.2, flow = false }) => {
    const wrapped = lines(text, size, box.w);
    doc.setFont('helvetica', style); doc.setFontSize(size); doc.setTextColor(...color);
    let cursor = at;
    wrapped.forEach((line) => {
      if (flow && cursor + step(size) > BOTTOM) { doc.addPage(); cursor = TOP; }
      doc.text(line, box.x, cursor);
      cursor += step(size);
    });
    return cursor + gap;
  };

  // Height a block will take in a box, to decide where a row starts.
  const heightOf = (b, box) => {
    if (b.kind === 'heading') return 14;
    let h = step(10.5) + 0.2 + (b.subtitle ? lines(b.subtitle, 7.5, box.w).length * step(7.5) + 0.6 : 0);
    if (b.kind === 'chart') h += (CHART_MM[b.height] || CHART_MM.normal) + 1;
    else if (b.kind === 'table') {
      const { size, pad } = tableType(b, box.w);
      h += (b.rows.length + 1) * (size * PT * 1.15 + 2 * pad) + 4;
    } else if (b.kind === 'stats') h += box.w < 110 ? b.items.length * 7 + 4 : 16;
    else h += lines(b.kind === 'error' ? b.error : b.text, 9.5, box.w).length * step(9.5) + 1.5;
    if (b.note && b.kind !== 'error') h += lines(b.note, 7, box.w).length * step(7) + 0.5;
    return h;
  };

  const draw = async (b, box, top, flow) => {
    let at = top;
    if (b.kind === 'heading') {
      at = write(b.text, box, at + 2, { size: 13, style: 'bold', gap: 0.4 });
      doc.setDrawColor(210); doc.setLineWidth(0.2); doc.line(box.x, at, box.x + box.w, at);
      return at + 4;
    }
    at = write(b.title, box, at, { size: 10.5, style: 'bold', gap: 0.2 });
    if (b.subtitle) at = write(b.subtitle, box, at, { size: 7.5, color: GRAY, gap: 0.6 });
    const margin = { left: box.x, right: W - box.x - box.w, bottom: 16, top: TOP };

    if (b.kind === 'error') {
      at = write(b.error, box, at, { size: 8.5, color: RED, flow });
    } else if (b.kind === 'text') {
      at = write(b.text, box, at, { size: 9.5, gap: 1.5, flow });
    } else if (b.kind === 'stats') {
      const stacked = box.w < 110;
      autoTable(doc, {
        startY: at, margin, tableWidth: box.w, theme: 'plain',
        body: stacked
          ? b.items.map((it) => [latin1(it.label), latin1(it.value)])
          : [b.items.map((it) => latin1(it.label)), b.items.map((it) => latin1(it.value))],
        styles: { font: 'helvetica', halign: 'left', cellPadding: { top: 0.6, bottom: 0.6, left: 0, right: 2 } },
        didParseCell: (d) => {
          const label = stacked ? d.column.index === 0 : d.row.index === 0;
          if (label) { d.cell.styles.fontSize = 7; d.cell.styles.textColor = GRAY; return; }
          d.cell.styles.fontSize = stacked ? 10 : 12; d.cell.styles.fontStyle = 'bold';
          if (stacked) d.cell.styles.halign = 'right';
          const tone = b.items[stacked ? d.row.index : d.column.index]?.tone;
          d.cell.styles.textColor = tone === 'pos' ? GREEN : tone === 'neg' ? RED : [30, 30, 30];
        },
      });
      at = doc.lastAutoTable.finalY + 4;
    } else if (b.kind === 'table') {
      const { size, pad, first } = tableType(b, box.w);
      autoTable(doc, {
        startY: at, margin, tableWidth: box.w, theme: 'grid',
        head: [b.columns.map((c) => latin1(c.label))],
        body: b.rows.map((r) => r.cells.map(latin1)),
        styles: { font: 'helvetica', fontSize: size, cellPadding: pad, halign: 'right',
          lineColor: [225, 225, 225], lineWidth: 0.2, textColor: [40, 40, 40],
          overflow: first ? 'visible' : 'linebreak' },
        headStyles: { fillColor: [240, 240, 240], textColor: [60, 60, 60], fontStyle: 'bold' },
        columnStyles: Object.fromEntries(b.columns.map((c, i) => [i,
          c.align === 'left' ? { halign: 'left', ...(first && i === 0 ? { cellWidth: first } : {}) }
            : (first ? {} : { cellWidth: 'wrap' })])),
        didParseCell: (d) => {
          if (d.section !== 'body') return;
          const r = b.rows[d.row.index];
          if (r.bold) { d.cell.styles.fontStyle = 'bold'; d.cell.styles.fillColor = HOUSE_SHADE; }
          const tone = r.tones?.[d.column.index];
          if (tone === 'pos') d.cell.styles.textColor = GREEN;
          else if (tone === 'neg') d.cell.styles.textColor = RED;
        },
      });
      at = doc.lastAutoTable.finalY + 4;
    } else if (b.kind === 'chart') {
      const mm = CHART_MM[b.height] || CHART_MM.normal;
      // The labels at the end of the lines replace the legend, so a line
      // chart needs no room under its axis for one.
      const lineChart = !(b.traces || []).some((tr) => tr.type === 'histogram');
      const margin = { l: 135, r: 30, t: 40, b: lineChart || (b.traces || []).length < 2 ? 95 : 125 };
      const { data, layout, labelMargin } = plotOf(b, {
        cfg, paper: true, plotPx: mm * PX_PER_MM - margin.t - margin.b, compact: box.w < 80 });
      margin.r = Math.max(margin.r, labelMargin);
      const img = await Plotly.toImage(
        { data, layout: paperLayout(layout, { margin, widthMm: box.w }) },
        { format: 'png', width: Math.round(box.w * PX_PER_MM), height: Math.round(mm * PX_PER_MM), scale: 1.2 });
      // 'FAST' = Flate: jsPDF stores the PNG uncompressed unless asked.
      doc.addImage(img, 'PNG', box.x, at, box.w, mm, undefined, 'FAST');
      at += mm + 1;
    }
    if (b.note && b.kind !== 'error') at = write(b.note, box, at, { size: 7, color: GRAY, gap: 0.5, flow });
    return at;
  };

  // ---- Masthead -------------------------------------------------------------
  const page = { x: M, w: inner };
  y = write(sheet.name || 'Factsheet', page, y, { size: 17, style: 'bold', gap: 0.6 });
  y = write([sheet.team, `Fund ${rendered.fund}`, rendered.house,
    rendered.control ? `Control date ${fDate(rendered.control)}` : null].filter(Boolean).join(' · '),
  page, y, { size: 9, color: GRAY, gap: 1 });
  doc.setDrawColor(208, 43, 31); doc.setLineWidth(0.6); doc.line(M, y, W - M, y);
  y += 6;

  // ---- Rows -----------------------------------------------------------------
  const boxed = (row) => {
    let used = 0;
    return row.map((b) => {
      const box = { x: M + used * unit, w: b.span * unit - GUTTER };
      used += b.span;
      return { b, box };
    });
  };
  // A row starts on the next page when it does not fit; a table or a text
  // alone in its row only needs room to begin, and flows on.
  const roomFor = (cells) => (cells.length === 1 && ['table', 'text'].includes(cells[0].b.kind)
    ? 24 : Math.max(...cells.map((c) => heightOf(c.b, c.box))));
  const allRows = rowsOf(rendered.blocks);
  for (let n = 0; n < allRows.length; n += 1) {
    const cells = boxed(allRows[n]);
    const alone = cells.length === 1;
    let needed = roomFor(cells);
    // A heading travels with the row it opens: never last on a page.
    if (cells[0].b.kind === 'heading' && n + 1 < allRows.length) {
      needed += Math.min(roomFor(boxed(allRows[n + 1])), BOTTOM - TOP - needed);
    }
    if (y + needed > BOTTOM && y > TOP + 4) { doc.addPage(); y = TOP; }

    const startPage = doc.getNumberOfPages();
    let end = y;
    for (const c of cells) {
      doc.setPage(alone ? doc.getNumberOfPages() : startPage);
      const done = await draw(c.b, c.box, y, alone);
      end = alone ? done : Math.max(end, done);
    }
    doc.setPage(doc.getNumberOfPages());
    y = end + 4;
  }

  // ---- Footer on every page -------------------------------------------------
  const pages = doc.getNumberOfPages();
  const today = new Date();
  const stamp = `${String(today.getDate()).padStart(2, '0')}/${String(today.getMonth() + 1).padStart(2, '0')}/${today.getFullYear()}`;
  for (let p = 1; p <= pages; p += 1) {
    doc.setPage(p);
    doc.setFont('helvetica', 'normal'); doc.setFontSize(7); doc.setTextColor(...GRAY);
    doc.text(latin1(`${sheet.name || 'Factsheet'} · generated ${stamp} from Profuturo Analytics`), M, H - 7);
    doc.text(`${p} / ${pages}`, W - M, H - 7, { align: 'right' });
  }

  const safe = (sheet.name || 'Factsheet').replace(/[\\/:*?"<>|]+/g, ' ').trim();
  const date = rendered.control ? ` ${fDate(rendered.control).replace(/\//g, '-')}` : '';
  doc.save(`${safe}${date}.pdf`);
  return { pages };
}
