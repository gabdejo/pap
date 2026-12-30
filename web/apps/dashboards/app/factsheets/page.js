// web/apps/dashboards/app/factsheets/page.js
// ---------------------------------------------------------------------------
// Factsheets · Builder: a team composes a sheet from the catalog of blocks
// (for now, those of SPP Unit Value and Benchmarks, plus free text), sees
// it computed at a fund type and a control date, saves it as a template and
// downloads it as a PDF.
//
// Left: the sheet's settings, its blocks in order (title, parameters,
// move, remove) and the catalog to add from. Right: the preview, which is
// the answer of /api/factsheets/render to exactly what is on the left -
// asked again a moment after each change. A template stores the blocks and
// their parameters, never the figures: the control date is chosen each
// time the sheet is produced.
//
// The sheet is modular: a grid of six columns where each block takes a
// third, a half, two thirds or the whole width (consecutive blocks share a
// row while they fit) and a chart has a height. Blocks are reordered by
// dragging their grip or with the arrows, and can be duplicated.
// ---------------------------------------------------------------------------
'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { apiGet, apiSend } from '../../lib/api';
import { fDate, nInt } from '../../lib/spp';
import Echo from '../../components/Echo';
import SppSeg from '../../components/SppSeg';
import { BlockView, HEIGHT_LABELS, WIDTH_LABELS } from './blocks';
import { downloadFactsheet } from './pdf';

const EMPTY = { template_id: null, name: '', team: '', description: '', fund: null,
  settings: { orientation: 'portrait' }, blocks: [] };
let nextId = 1;
const withIds = (blocks) => (blocks || []).map((b) => ({ ...b, params: { ...(b.params || {}) }, id: nextId++ }));

// One parameter of a block, by the type the catalog declares.
function ParamInput({ spec, value, onChange, periods, benchmarks, rivals }) {
  const id = `${spec.key}-${useRef(nextId++).current}`;
  const shown = value ?? spec.default ?? '';
  let input;
  if (spec.type === 'period') {
    input = (
      <select id={id} className="select" value={shown} onChange={(e) => onChange(e.target.value)}>
        {periods.map((p) => <option key={p} value={p}>{p}</option>)}
      </select>
    );
  } else if (spec.type === 'benchmark') {
    input = (
      <select id={id} className="select" value={shown} onChange={(e) => onChange(e.target.value)}>
        <option value="">The fund's benchmark</option>
        {benchmarks.map((b) => (
          <option key={b.procode} value={b.procode}>
            {b.display_name}{b.fund != null ? ` · F${b.fund}` : ''}</option>
        ))}
      </select>
    );
  } else if (spec.type === 'against') {
    input = (
      <select id={id} className="select" value={shown} onChange={(e) => onChange(e.target.value)}>
        <option value="benchmark">The benchmark</option>
        {rivals.map((a) => <option key={a} value={a}>{a}</option>)}
      </select>
    );
  } else if (spec.type === 'text') {
    input = (
      <textarea id={id} className="date-input fs-textarea" rows={3} value={shown}
        onChange={(e) => onChange(e.target.value)} />
    );
  } else {
    input = (
      <input id={id} className="date-input" type="number" min="1" step="1" style={{ width: 90 }} value={shown}
        onChange={(e) => onChange(e.target.value === '' ? '' : Number(e.target.value))} />
    );
  }
  return (
    <div className={`field${spec.type === 'text' ? ' fs-field-wide' : ''}`}>
      <label htmlFor={id}>{spec.label}</label>{input}
    </div>
  );
}

export default function FactsheetsPage() {
  const [catalog, setCatalog] = useState(null);
  const [periods, setPeriods] = useState([]);
  const [cfg, setCfg] = useState(null);
  const [benchmarks, setBenchmarks] = useState([]);
  const [templates, setTemplates] = useState([]);
  const [sheet, setSheet] = useState(EMPTY);
  const [date, setDate] = useState('');
  const [rendered, setRendered] = useState(null);
  const [renderError, setRenderError] = useState('');
  const [echo, setEcho] = useState('');
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [making, setMaking] = useState(false);
  // Reordering by drag: the block being dragged and the one it is over.
  const [drag, setDrag] = useState(null);
  const [over, setOver] = useState(null);

  const loadTemplates = () => apiGet('/api/factsheets')
    .then((j) => setTemplates(j.templates || [])).catch(() => setTemplates([]));
  useEffect(() => {
    apiGet('/api/factsheets/catalog')
      .then((j) => { setCatalog(j.blocks || []); setPeriods(j.periods || []); })
      .catch(() => setCatalog([]));
    apiGet('/api/spp/config').then(setCfg).catch(() => {});
    apiGet('/api/benchmarks').then((j) => setBenchmarks(j.benchmarks || [])).catch(() => {});
    loadTemplates();
  }, []);

  const byKey = useMemo(() => Object.fromEntries((catalog || []).map((b) => [b.key, b])), [catalog]);
  const modules = useMemo(() => {
    const out = [];
    (catalog || []).forEach((b) => {
      let g = out.find((x) => x.module === b.module);
      if (!g) { g = { module: b.module, blocks: [] }; out.push(g); }
      g.blocks.push(b);
    });
    return out;
  }, [catalog]);
  const funds = cfg?.funds || [0, 1, 2, 3];
  const fund = sheet.fund ?? funds[funds.length > 2 ? 2 : 0];
  const rivals = (cfg?.afps || []).map((a) => a.name).filter((a) => a !== cfg?.house);

  const patch = (changes) => { setSheet((s) => ({ ...s, ...changes })); setEcho(''); setConfirmDelete(false); };
  const setBlocks = (fn) => patch({ blocks: fn(sheet.blocks) });
  const addBlock = (spec) => setBlocks((bs) => [...bs,
    { id: nextId++, key: spec.key, title: '', params: {}, width: 'full', height: 'normal' }]);
  const duplicateBlock = (i) => setBlocks((bs) => [...bs.slice(0, i + 1),
    { ...bs[i], params: { ...bs[i].params }, id: nextId++ }, ...bs.slice(i + 1)]);
  const dropOn = (i) => {
    if (drag !== null && drag !== i) {
      setBlocks((bs) => {
        const out = [...bs];
        const [moved] = out.splice(drag, 1);
        out.splice(i, 0, moved);
        return out;
      });
    }
    setDrag(null); setOver(null);
  };
  const editBlock = (id, changes) => setBlocks((bs) => bs.map((b) => (b.id === id ? { ...b, ...changes } : b)));
  const moveBlock = (i, step) => setBlocks((bs) => {
    const j = i + step;
    if (j < 0 || j >= bs.length) return bs;
    const out = [...bs];
    [out[i], out[j]] = [out[j], out[i]];
    return out;
  });

  const openTemplate = (id) => {
    setEcho(''); setConfirmDelete(false);
    if (!id) { setSheet(EMPTY); return; }
    const t = templates.find((x) => String(x.template_id) === String(id));
    if (t) setSheet({ ...t, settings: { ...EMPTY.settings, ...(t.settings || {}) }, blocks: withIds(t.blocks) });
  };

  // What the API is asked: the blocks as they are, without the local ids.
  const payloadBlocks = sheet.blocks.map((b) => ({
    key: b.key, title: b.title, params: b.params, width: b.width || 'full', height: b.height || 'normal' }));
  const orientation = sheet.settings?.orientation || 'portrait';
  const renderKey = JSON.stringify([fund, date, payloadBlocks]);
  useEffect(() => {
    if (!sheet.blocks.length) { setRendered(null); setRenderError(''); return undefined; }
    let live = true;
    const timer = setTimeout(async () => {
      const r = await apiSend('/api/factsheets/render', 'POST', { fund, date: date || null, blocks: payloadBlocks });
      if (!live) return;
      if (r.ok) { setRendered(r.data); setRenderError(''); } else setRenderError(r.data.detail);
    }, 500);
    return () => { live = false; clearTimeout(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [renderKey]);
  // The preview belongs to the blocks on the left only while both agree.
  const fresh = rendered && rendered.blocks.length === sheet.blocks.length
    && rendered.blocks.every((b, i) => b.key === sheet.blocks[i].key);

  const save = async (asNew) => {
    const body = { name: sheet.name, team: sheet.team, description: sheet.description, fund,
      settings: { orientation }, blocks: payloadBlocks };
    const update = sheet.template_id && !asNew;
    const r = update
      ? await apiSend(`/api/factsheets/${sheet.template_id}`, 'PUT', body)
      : await apiSend('/api/factsheets', 'POST', body);
    if (!r.ok) { setEcho({ ok: false, text: r.data.detail }); return; }
    await loadTemplates();
    setSheet({ ...r.data, settings: { ...EMPTY.settings, ...(r.data.settings || {}) }, blocks: withIds(r.data.blocks) });
    setEcho({ ok: true, text: `${r.data.name} saved: ${nInt(r.data.blocks.length)} block(s).` });
  };
  const remove = async () => {
    setConfirmDelete(false);
    const r = await apiSend(`/api/factsheets/${sheet.template_id}`, 'DELETE');
    if (!r.ok) { setEcho({ ok: false, text: r.data.detail }); return; }
    await loadTemplates();
    setEcho({ ok: true, text: `${sheet.name} removed.` });
    setSheet(EMPTY);
  };
  const download = async () => {
    setMaking(true);
    try {
      // The layout on paper is the one on screen now, even if it changed
      // after the figures were last computed.
      const laidOut = { ...rendered, blocks: rendered.blocks.map((b, i) => ({
        ...b, width: sheet.blocks[i].width || 'full', height: sheet.blocks[i].height || 'normal' })) };
      const out = await downloadFactsheet({ sheet, rendered: laidOut, cfg });
      setEcho({ ok: true, text: `PDF downloaded: ${nInt(out.pages)} page(s).` });
    } catch (e) {
      setEcho({ ok: false, text: `The PDF could not be built: ${e.message}` });
    }
    setMaking(false);
  };

  return (
    <div className="bm-page fs-page">
      <div className="page-brand-block">
        <div className="page-brand-name">Profuturo Analytics</div>
        <div className="page-dashboard-title">Factsheets</div>
      </div>
      <p className="page-sub">
        Compose a sheet from the tables, charts and figures of the platform · {catalog ? `${nInt(catalog.length)} blocks in the catalog` : '—'}
        {' '}(SPP Unit Value, Benchmarks and free text) · {nInt(templates.length)} saved
      </p>

      <div className="panel">
        <div className="controls spp-controls">
          <div className="field"><label htmlFor="fs-template">Factsheet</label>
            <select id="fs-template" className="select" value={sheet.template_id ?? ''}
              onChange={(e) => openTemplate(e.target.value)}>
              <option value="">New factsheet</option>
              {templates.map((t) => (
                <option key={t.template_id} value={t.template_id}>{t.team ? `${t.team} · ` : ''}{t.name}</option>
              ))}
            </select></div>
          <div className="field"><label htmlFor="fs-name">Name</label>
            <input id="fs-name" className="date-input" style={{ width: 240 }} value={sheet.name}
              placeholder="e.g. Fund 2 · monthly" onChange={(e) => patch({ name: e.target.value })} /></div>
          <div className="field"><label htmlFor="fs-team">Team</label>
            <input id="fs-team" className="date-input" style={{ width: 150 }} value={sheet.team}
              placeholder="e.g. Equities" onChange={(e) => patch({ team: e.target.value })} /></div>
          <div className="field"><label>Fund</label>
            <SppSeg items={funds.map((f) => [`Fund ${f}`, f])} value={fund} onChange={(f) => patch({ fund: f })} /></div>
          <div className="field"><label htmlFor="fs-date">Control date</label>
            <input id="fs-date" className="date-input" type="date" value={date || rendered?.control || ''}
              title="Every block is computed as of this date; empty follows the last close"
              onChange={(e) => setDate(e.target.value)} /></div>
          <div className="field"><label>Page</label>
            <SppSeg items={[['Portrait', 'portrait'], ['Landscape', 'landscape']]} value={orientation}
              onChange={(o) => patch({ settings: { ...sheet.settings, orientation: o } })} /></div>
        </div>
        <div className="controls" style={{ marginTop: 10, alignItems: 'center' }}>
          <button type="button" className="btn primary" disabled={!sheet.name.trim() || !sheet.blocks.length}
            onClick={() => save(false)}>{sheet.template_id ? 'Save changes' : 'Save factsheet'}</button>
          {sheet.template_id && (
            <button type="button" className="btn" disabled={!sheet.name.trim()} onClick={() => save(true)}
              title="Keeps the saved one and stores this as another; change the name first">Save as new</button>
          )}
          {sheet.template_id && (confirmDelete ? (
            <span className="bm-confirm">Remove {sheet.name}? There is no undo.
              <button type="button" className="btn active" onClick={remove}>Yes, remove</button>
              <button type="button" className="btn" onClick={() => setConfirmDelete(false)}>Cancel</button></span>
          ) : <button type="button" className="btn" onClick={() => setConfirmDelete(true)}>Remove</button>)}
          <span style={{ flex: 1 }} />
          {date && <button type="button" className="btn" onClick={() => setDate('')}>Last close</button>}
          <button type="button" className="btn primary" disabled={!fresh || making} onClick={download}
            title="The sheet as previewed, on A4">{making ? 'Building the PDF…' : '↓ Download PDF'}</button>
        </div>
        <Echo echo={echo} />
      </div>

      <div className="fs-split">
        <div>
          <div className="panel">
            <div className="panel-title">Blocks in the sheet</div>
            {!sheet.blocks.length && (
              <p className="page-sub dim">Empty. Add blocks from the catalog below; they print in this order.</p>
            )}
            {sheet.blocks.length > 0 && (
              <p className="page-sub dim">Drag a block by its grip to move it. Blocks narrower than the
                sheet share a row with the next ones while they fit.</p>
            )}
            {sheet.blocks.map((b, i) => {
              const spec = byKey[b.key];
              return (
                <div key={b.id}
                  className={`fs-item${drag === i ? ' fs-item-dragging' : ''}${over === i && drag !== null && drag !== i ? ' fs-item-over' : ''}`}
                  onDragOver={(e) => { if (drag !== null) { e.preventDefault(); setOver(i); } }}
                  onDrop={(e) => { e.preventDefault(); dropOn(i); }}>
                  <div className="fs-item-head">
                    <span className="fs-grip" draggable title="Drag to reorder" aria-hidden="true"
                      onDragStart={(e) => {
                        setDrag(i);
                        e.dataTransfer.effectAllowed = 'move';
                        e.dataTransfer.setData('text/plain', String(i));
                      }}
                      onDragEnd={() => { setDrag(null); setOver(null); }}>⠿</span>
                    <span className="fs-item-n">{i + 1}</span>
                    <input className="date-input fs-item-title" value={b.title} aria-label={`Title of block ${i + 1}`}
                      placeholder={spec?.title || b.key} onChange={(e) => editBlock(b.id, { title: e.target.value })} />
                    <span className="fs-tag">{spec ? spec.module : 'not in the catalog'}</span>
                    <button type="button" className="btn" disabled={i === 0} aria-label={`Move block ${i + 1} up`}
                      onClick={() => moveBlock(i, -1)}>↑</button>
                    <button type="button" className="btn" disabled={i === sheet.blocks.length - 1}
                      aria-label={`Move block ${i + 1} down`} onClick={() => moveBlock(i, 1)}>↓</button>
                    <button type="button" className="btn" aria-label={`Duplicate block ${i + 1}`}
                      title="Duplicate this block" onClick={() => duplicateBlock(i)}>⧉</button>
                    <button type="button" className="btn danger" aria-label={`Remove block ${i + 1}`}
                      onClick={() => setBlocks((bs) => bs.filter((x) => x.id !== b.id))}>✕</button>
                  </div>
                  {spec && spec.kind !== 'heading' && (
                    <div className="controls fs-item-params">
                      <div className="field"><label>Width</label>
                        <SppSeg items={WIDTH_LABELS} value={b.width || 'full'}
                          onChange={(w) => editBlock(b.id, { width: w })} /></div>
                      {spec.kind === 'chart' && (
                        <div className="field"><label>Height</label>
                          <SppSeg items={HEIGHT_LABELS} value={b.height || 'normal'}
                            onChange={(h) => editBlock(b.id, { height: h })} /></div>
                      )}
                    </div>
                  )}
                  {spec?.params.length > 0 && (
                    <div className="controls fs-item-params">
                      {spec.params.map((p) => (
                        <ParamInput key={p.key} spec={p} value={b.params[p.key]} periods={periods}
                          benchmarks={benchmarks} rivals={rivals}
                          onChange={(v) => editBlock(b.id, { params: { ...b.params, [p.key]: v } })} />
                      ))}
                    </div>
                  )}
                </div>
              );
            })}
          </div>

          <div className="panel">
            <div className="panel-title">Catalog</div>
            <p className="page-sub">What a sheet can hold today. Each block is the same figure its screen shows,
              computed at the sheet's fund and control date.</p>
            {catalog === null ? <div className="loading">Loading…</div> : modules.map((g) => (
              <div key={g.module} className="fs-catalog-group">
                <div className="fs-catalog-module">{g.module}</div>
                {g.blocks.map((spec) => (
                  <div key={spec.key} className="fs-catalog-item">
                    <div>
                      <div><b>{spec.title}</b> <span className="fs-tag">{spec.kind}</span></div>
                      <div className="page-sub dim" style={{ margin: 0 }}>{spec.description}</div>
                    </div>
                    <button type="button" className="btn" aria-label={`Add ${spec.title}`}
                      onClick={() => addBlock(spec)}>+ Add</button>
                  </div>
                ))}
              </div>
            ))}
          </div>
        </div>

        <div className="panel fs-preview">
          <div className="panel-title">Preview</div>
          {!sheet.blocks.length ? (
            <p className="page-sub dim">The sheet appears here as you add blocks.</p>
          ) : renderError ? <p className="page-sub neg">{renderError}</p>
            : !rendered ? <div className="loading">Loading…</div> : (
              <div className={fresh ? undefined : 'fs-stale'}>
                <div className="fs-sheet-head">
                  <div className="fs-sheet-name">{sheet.name || 'Untitled factsheet'}</div>
                  <div className="page-sub" style={{ margin: 0 }}>
                    {[sheet.team, `Fund ${rendered.fund}`, rendered.house,
                      rendered.control ? `Control date ${fDate(rendered.control)}` : null].filter(Boolean).join(' · ')}
                  </div>
                </div>
                <div className="fs-grid">
                  {rendered.blocks.map((b, i) => {
                    const mine = sheet.blocks[i] || {};
                    const width = b.kind === 'heading' ? 'full' : (mine.width || b.width || 'full');
                    return (
                      <div key={mine.id ?? i} className={`fs-cell fs-w-${width}`}>
                        <BlockView block={b} cfg={cfg} height={mine.height || b.height} width={width} />
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
        </div>
      </div>
    </div>
  );
}
