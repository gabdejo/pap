// web/apps/dashboards/app/benchmarks/registro/BenchmarkEditor.js
// ---------------------------------------------------------------------------
// The composite indices (benchmarks, targets): which exist, and the editor
// of their VERSIONED definition - the Registry view of the Benchmarks module.
//
// A benchmark is a portfolio row with a level series; what it is made of
// lives in append-only versions (dim_benchmark_version). This editor never
// edits or deletes a version: every change - new weights, a swapped ticker,
// a correction - is a NEW version with its effective date, a change type
// and a reason that cannot be blank. The history on the right is the
// changelog view, read back from the database, not something kept here.
//
// Saving a version also materializes the benchmark (levels, valuation and
// holdings) in the shared background task; the component is handed the
// task hook by the page that mounts it. Constituents come from ONE catalog:
// the pipeline's priced series (series_registry / fact_prices), minus the
// model series themselves. A Bloomberg ticker the pipelines do not carry
// yet is registered from here too, in a folded block under the search.
//
// Rebalancing is the operator's choice, per version:
//   Manual  the weights a version declares are struck at its effective date
//           and drift with prices until the next version - that new version
//           IS the rebalance (buy_and_hold in the analytics module).
//   Daily   the weights are restored every day, so each day's return is the
//           weighted sum of the constituents' returns (fixed_weights with a
//           daily frequency).
//   Monthly, Quarterly, Semiannual
//           the weights are restored on the first day of every month,
//           quarter (Jan, Apr, Jul, Oct) or half-year (Jan, Jul) and drift
//           in between (fixed_weights with that frequency).
// A new version starts from the choice of the latest one. A method the
// buttons do not cover (fixed weights rebalanced annually, a heuristic)
// is KEPT: it shows as one more choice, selected, and the new version is
// saved with the same method and frequency unless the operator picks
// another.
// ---------------------------------------------------------------------------
'use client';

import { useEffect, useState } from 'react';

import Echo from '../../../components/Echo';
import Log from '../../../components/Log';
import SppSeg from '../../../components/SppSeg';
import useShowAll from '../../../components/useShowAll';
import { apiGet, apiSend } from '../../../lib/api';
import { apiUrl, fDate, fTime, nInt, todayLocal } from '../../../lib/spp';

// What the editor's "Rebalancing" choice saves as the version's method.
const REBALANCING = {
  manual: { method: 'buy_and_hold', rebalance_frequency: null },
  daily: { method: 'fixed_weights', rebalance_frequency: 'daily' },
  monthly: { method: 'fixed_weights', rebalance_frequency: 'monthly' },
  quarterly: { method: 'fixed_weights', rebalance_frequency: 'quarterly' },
  semiannual: { method: 'fixed_weights', rebalance_frequency: 'semiannual' },
};
const REBALANCING_CHOICES = [['Manual', 'manual'], ['Daily', 'daily'], ['Monthly', 'monthly'],
  ['Quarterly', 'quarterly'], ['Semiannual', 'semiannual']];
// A version may carry a method or a frequency the buttons do not offer
// (fixed weights rebalanced annually; a heuristic). 'keep' is that one:
// read as what it is and saved as it came, never as "manual" - that
// turned such a basket into buy_and_hold on the next save.
const rebalancingOf = (v) => {
  if (!v || v.method === 'buy_and_hold') return 'manual';
  return v.method === 'fixed_weights' && REBALANCING[v.rebalance_frequency]
    ? v.rebalance_frequency : 'keep';
};
const METHOD_LABELS = {
  buy_and_hold: 'Manual rebalancing', fixed_weights: 'Fixed weights (periodic rebalancing)', heuristic: 'Heuristic',
};
const FREQUENCY_LABELS = {
  daily: 'daily', monthly: 'monthly', quarterly: 'quarterly', semiannual: 'semiannual', annual: 'annual',
};
// How a version is rebalanced, in one word: manual, daily, monthly...
const rebalancingName = (v) => {
  const kind = rebalancingOf(v);
  if (kind !== 'keep') return kind;
  return v.method === 'fixed_weights'
    ? (FREQUENCY_LABELS[v.rebalance_frequency] || v.rebalance_frequency || 'fixed weights')
    : (METHOD_LABELS[v.method] || v.method).toLowerCase();
};
const capital = (s) => s.charAt(0).toUpperCase() + s.slice(1);
// What a choice saves: 'keep' is the latest version's own method and frequency.
const savedRebalancing = (choice, latest) => (choice === 'keep' && rebalancingOf(latest) === 'keep'
  ? { method: latest.method, rebalance_frequency: latest.rebalance_frequency || null }
  : REBALANCING[choice] || REBALANCING.manual);
// What the preview prices a choice as: the frequency of fixed weights, or held.
const previewRebalancing = (choice, latest) => {
  const saved = savedRebalancing(choice, latest);
  return saved.method === 'fixed_weights' ? saved.rebalance_frequency : 'manual';
};
const PREVIEW_RESTORED = {
  daily: ' restored every day (each day is the weighted sum of the constituents\' changes)',
  monthly: ' restored on the first day of every month',
  quarterly: ' restored on the first day of every quarter',
  semiannual: ' restored on the first day of every half-year (1 January and 1 July)',
  annual: ' restored on the first day of every year',
};
const ENTITY_TYPES = { security: 'Security (stock, ETF, bond)', index: 'Index', fund: 'Fund' };
const STATUS = {
  active: 'active', 'backfill-pending': 'history pending', suspended: 'suspended',
  inactive: 'inactive', 'error-hold': 'on error hold',
};
const CHANGE_TYPES = {
  initial: 'Initial version', rebalance: 'Rebalance', methodology: 'Methodology change',
  constituent_change: 'Constituent change', correction: 'Correction',
};
const CHANGE_MARK = { added: '+ new', dropped: '− out', reweighted: '≠ weight', unchanged: '' };

// Small key/value report table, the same one the rest of the view uses.
function Report({ rows }) {
  return (
    <table className="spp-report"><tbody>
      {rows.map(([a, b], i) => (
        <tr key={i}><td>{a}</td><td className="num">{b}</td></tr>
      ))}
    </tbody></table>
  );
}

const pctOf = (w) => `${(w * 100).toLocaleString('es-PE', { maximumFractionDigits: 2 })} %`;

// How a stored constituent converts, as text: " × USDPEN", " ÷ USDPEN",
// " × ACWI ÷ QQQ"; empty when it does not.
export const conversionOf = (c) => (
  (c.fx_series_id ? ` × ${c.fx_procode || 'FX'}` : '')
  + (c.fx_divisor_series_id ? ` ÷ ${c.fx_divisor_procode || 'FX'}` : ''));

const px = (v) => (v == null ? '—'
  : v.toLocaleString('es-PE', { minimumFractionDigits: 2, maximumFractionDigits: 4 }));

// The basket in the editor, priced before it is saved: the series it
// draws from with their conversions, then the index they chain into, day
// by day. Each constituent cell is the converted price over how it was
// reached (raw price and factor) and its weight that day.
function BasketPreview({ preview, empty }) {
  return (
    <div className="bm-preview">
      <div className="panel-title">Basket preview</div>
      {empty ? (
        <p className="page-sub dim">Add series to the basket to see them here, with their
          conversions and the index they build.</p>
      ) : !preview ? <div className="loading">Loading…</div> : (
        <>
          <p className="page-sub">Not saved. The series in the editor and what each one is
            converted with.</p>
          <table className="spp-report bm-preview-series"><tbody>
            {preview.constituents.map((c) => (
              <tr key={c.series_id}>
                <td><span className="mono">{c.label}</span>
                  <span className="dim"> · {c.field} · {c.source}</span>
                  <div className={c.fx_procode || c.fx_divisor_procode ? '' : 'dim'}>
                    {c.fx_procode || c.fx_divisor_procode
                      ? <>price{c.fx_procode ? <> × <span className="mono">{c.fx_procode}</span></> : null}
                        {c.fx_divisor_procode ? <> ÷ <span className="mono">{c.fx_divisor_procode}</span></> : null}</>
                      : 'no conversion'}
                  </div></td>
                <td className={`num ${c.converted_points ? 'dim' : 'neg'}`}>
                  {c.converted_points
                    ? <>{fDate(c.from)} – {fDate(c.to)}<br />{nInt(c.converted_points)} converted prices</>
                    : (c.points ? 'the conversion has no data' : 'no prices yet')}</td>
              </tr>
            ))}
          </tbody></table>

          <div className="panel-title" style={{ marginTop: 14, fontSize: 13 }}>Index construction</div>
          {preview.problem ? <p className="page-sub neg">{preview.problem}</p> : (
            <>
              <p className="page-sub">Struck at 100 on {fDate(preview.start)} with the weights above,
                {PREVIEW_RESTORED[preview.rebalance] || ' then held (they drift with prices)'}: {nInt(preview.dates)} dates to {fDate(preview.end)}, the last {preview.rows.length} shown.
                {preview.weights_ok ? '' : ' The weights do not sum to 1 or 100 yet: shown in proportion.'}</p>
              <div className="table-wrap bm-preview-table">
                <table>
                  <thead><tr><th className="bm-name">Date</th>
                    {preview.constituents.map((c) => <th key={c.series_id}>{c.label}</th>)}
                    <th>Index</th><th>Daily</th></tr></thead>
                  <tbody>
                    {preview.rows.map((r) => (
                      <tr key={r.date}>
                        <td className="bm-name">{fDate(r.date)}</td>
                        {r.legs.map((l, i) => (
                          <td key={preview.constituents[i].series_id} className="num">
                            {px(l.converted)}
                            <div className="dim">
                              {l.factor != null && Math.abs(l.factor - 1) > 1e-12
                                ? `${px(l.raw)} × ${px(l.factor)} · ` : ''}
                              {(l.weight * 100).toLocaleString('es-PE', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}%
                            </div></td>
                        ))}
                        <td className="num"><b>{px(r.level)}</b></td>
                        <td className={`num ${r.change == null ? 'dim' : (r.change > 0 ? 'pos' : r.change < 0 ? 'neg' : '')}`}>
                          {r.change == null ? '—'
                            : `${r.change > 0 ? '+' : ''}${(r.change * 100).toLocaleString('es-PE', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}%`}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <p className="page-sub dim">Each constituent: its converted price, under it the raw
                price × the conversion factor of that day (when it converts) and its weight in the
                index. The preview stands on its own, from its first date; the saved benchmark
                chains the new basket to the level its earlier versions reached.</p>
            </>
          )}
        </>
      )}
    </div>
  );
}

// One side of a constituent's conversion: the chosen series as a chip, or
// a search box. The matches show only while there is text in the box and
// go when it is cleared or a series is picked - a list of every series
// has no place in a table cell.
function SeriesPicker({ sign, label, value, exclude = [], onChange }) {
  const [text, setText] = useState('');
  const [found, setFound] = useState(null);
  const q = text.trim();

  useEffect(() => {
    if (!q) { setFound(null); return undefined; }
    let live = true;
    // Wait for a pause in the typing before asking.
    const timer = setTimeout(() => {
      apiGet(`/api/benchmarks/series?q=${encodeURIComponent(q)}&limit=8`)
        .then((j) => { if (live) setFound(j.series || []); })
        .catch(() => { if (live) setFound([]); });
    }, 250);
    return () => { live = false; clearTimeout(timer); };
  }, [q]);

  if (value) {
    return (
      <div className="bm-pick">
        <span className="bm-pick-sign" aria-hidden="true">{sign}</span>
        <span className="bm-pick-chip mono">{value.label}
          <button type="button" aria-label={`${label}: remove ${value.label}`}
            onClick={() => onChange(null)}>✕</button></span>
      </div>
    );
  }
  const shown = (found || []).filter((s) => !exclude.includes(s.series_id));
  return (
    <div className="bm-pick">
      <span className="bm-pick-sign" aria-hidden="true">{sign}</span>
      <div className="bm-pick-box">
        <input className="date-input" placeholder="search a series…" aria-label={label}
          value={text} onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => e.key === 'Escape' && setText('')} />
        {q && found && (
          <ul className="bm-pick-list">
            {shown.map((s) => (
              <li key={s.series_id}>
                <button type="button"
                  onClick={() => { onChange({ series_id: s.series_id, label: s.label }); setText(''); }}>
                  <span className="mono">{s.label}</span>
                  <span className="dim"> · {s.detail}{s.points ? '' : ' · no prices yet'}</span>
                </button>
              </li>
            ))}
            {!shown.length && <li className="dim">No series matches.</li>}
          </ul>
        )}
      </div>
    </div>
  );
}

export default function BenchmarkEditor({ busy, task, start, onTaskDone }) {
  // ---- which benchmarks exist ----
  const [list, setList] = useState(null);
  const [selected, setSelected] = useState('');
  const loadList = () => apiGet('/api/benchmarks')
    .then((j) => {
      const items = j.benchmarks || [];
      setList(items);
      setSelected((s) => (s && items.some((b) => b.procode === s)) ? s : (items[0]?.procode || ''));
    })
    .catch(() => setList([]));
  const current = (list || []).find((b) => b.procode === selected) || null;

  // ---- create / rename, and the house fund it is the benchmark of ----
  const [newProcode, setNewProcode] = useState('');
  const [newName, setNewName] = useState('');
  const [newFund, setNewFund] = useState(null);
  const [funds, setFunds] = useState([0, 1, 2, 3]);
  const [houseName, setHouseName] = useState('');
  const [createEcho, setCreateEcho] = useState('');
  // The procode whose row shows the removal question, '' when none.
  const [deleting, setDeleting] = useState('');
  const removeBenchmark = async (b) => {
    setDeleting('');
    const r = await apiSend(`/api/benchmarks/${encodeURIComponent(b.procode)}`, 'DELETE');
    if (!r.ok) { setCreateEcho({ ok: false, text: r.data.detail }); return; }
    const n = r.data.removed || {};
    setCreateEcho({ ok: true, text: `${b.display_name} removed: ${nInt(n.dim_benchmark_version)} version(s), `
      + `${nInt(n.fact_prices)} computed day(s), ${nInt(n.fact_tracking_error)} tracking error row(s) `
      + 'measured against it and its fund link.' });
    loadList();
  };

  // The fund follows the code: an existing benchmark brings its own, a
  // new code ending in _F{n} proposes n; otherwise the operator picks.
  useEffect(() => {
    const code = newProcode.trim().toUpperCase();
    const existing = (list || []).find((b) => b.procode === code);
    if (existing && existing.fund != null) { setNewFund(existing.fund); return; }
    const m = /_F(\d)$/.exec(code);
    if (m) setNewFund(Number(m[1]));
  }, [newProcode, list]);

  const createBenchmark = async () => {
    setCreateEcho('');
    const r = await apiSend('/api/benchmarks', 'POST',
      { procode: newProcode.trim().toUpperCase(), display_name: newName.trim(), fund: newFund });
    if (!r.ok) { setCreateEcho({ ok: false, text: r.data.detail }); return; }
    setCreateEcho({ ok: true, text: `${r.data.procode}: "${r.data.display_name}" · Fund ${r.data.fund}.` });
    setNewProcode(''); setNewName(''); setNewFund(null);
    await loadList();
    setSelected(r.data.procode);
  };

  // ---- versions of the selected benchmark ----
  const [versions, setVersions] = useState([]);
  const [changelog, setChangelog] = useState([]);
  const loadVersions = (procode) => {
    if (!procode) { setVersions([]); setChangelog([]); return; }
    const p = encodeURIComponent(procode);
    apiGet(`/api/benchmarks/${p}/versions`).then((j) => setVersions(j.versions || [])).catch(() => setVersions([]));
    apiGet(`/api/benchmarks/${p}/changelog`).then((j) => setChangelog(j.changelog || [])).catch(() => setChangelog([]));
  };
  const latest = versions.length ? versions[versions.length - 1] : null;
  // The versions come in the order they were saved, and a later one can
  // declare an earlier date: the benchmark is declared from the earliest.
  const declaredFrom = versions.reduce(
    (first, v) => (first === null || v.effective_from < first ? v.effective_from : first), null);

  // ---- the new version form ----
  const [effectiveFrom, setEffectiveFrom] = useState('');
  const [changeType, setChangeType] = useState('rebalance');
  const [rebalance, setRebalance] = useState('manual');
  const [reason, setReason] = useState('');
  const [supportDoc, setSupportDoc] = useState('');
  const [recordedBy, setRecordedBy] = useState('');
  const [constituents, setConstituents] = useState([]);
  const [query, setQuery] = useState('');
  const [results, setResults] = useState(null);
  const [saveEcho, setSaveEcho] = useState('');
  const [preview, setPreview] = useState(null);     // the basket in the editor, priced

  useEffect(() => {
    setEffectiveFrom(todayLocal());
    // A ten-year history is the usual starting point for a new ticker.
    setTStart(`${Number(todayLocal().slice(0, 4)) - 10}-01-01`);
    loadList();
    // The house and its fund types, for the assignment.
    apiGet('/api/spp/config').then((c) => {
      if (c.funds?.length) setFunds(c.funds);
      setHouseName(c.house || '');
    }).catch(() => {});
  }, []);

  useEffect(() => { loadVersions(selected); setSaveEcho(''); }, [selected]);

  // The first version of a benchmark is 'initial'; afterwards the operator
  // says what kind of change it is.
  useEffect(() => {
    setChangeType(versions.length ? 'rebalance' : 'initial');
  }, [versions.length]);
  // A new version starts from the way the benchmark is rebalanced today.
  useEffect(() => { setRebalance(rebalancingOf(latest)); }, [latest?.version_id]);

  const [visibleResults, ShowMoreResults] = useShowAll(results || [], 8);

  // The basket as it would price, asked again a moment after each change
  // to it. Reads only: nothing is saved until "Save version".
  const previewRebalance = previewRebalancing(rebalance, latest);
  const previewKey = previewRebalance + JSON.stringify(constituents.map((c) => [
    c.series_id, c.weight, c.fx?.series_id || null, c.fxDivisor?.series_id || null]));
  useEffect(() => {
    if (!constituents.length) { setPreview(null); return undefined; }
    let live = true;
    const timer = setTimeout(async () => {
      const r = await apiSend('/api/benchmarks/preview', 'POST', {
        rows: 30,
        rebalance: previewRebalance,
        constituents: constituents.map((c) => ({
          label: c.label, series_id: c.series_id,
          weight: c.weight === '' || Number.isNaN(Number(c.weight)) ? null : Number(c.weight),
          fx_series_id: c.fx ? c.fx.series_id : null,
          fx_divisor_series_id: c.fxDivisor ? c.fxDivisor.series_id : null,
        })),
      });
      if (live) setPreview(r.ok ? r.data : { problem: r.data?.detail || 'The preview failed.', constituents: [], rows: [] });
    }, 400);
    return () => { live = false; clearTimeout(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [previewKey]);

  const searchSeries = async () => {
    try {
      const j = await apiGet(`/api/benchmarks/series?q=${encodeURIComponent(query)}`);
      setResults(j.series || []);
    } catch { setResults([]); }
  };

  // `points` travels with the row so a constituent that has no prices yet
  // (a ticker registered but not fetched) is flagged in the basket: the
  // materialization would fail loud on it.
  const addConstituent = (s) => {
    if (constituents.some((c) => c.series_id === s.series_id)) return;
    setConstituents([...constituents, {
      label: s.label, series_id: s.series_id, detail: s.detail, weight: '',
      fx: null, fxDivisor: null,
      points: s.points,
    }]);
  };

  // ---- a Bloomberg ticker the pipelines do not carry yet ----
  // Writes the registry only (entity, Bloomberg identifier, PX_LAST series
  // as backfill-pending); the Bloomberg machine fetches the history on its
  // next backfill run. Until then the series shows "no prices".
  const [tProcode, setTProcode] = useState('');
  const [tName, setTName] = useState('');
  const [tTicker, setTTicker] = useState('');
  const [tType, setTType] = useState('security');
  const [tStart, setTStart] = useState('');
  const [tickerEcho, setTickerEcho] = useState('');
  const canRegister = tProcode.trim() && tName.trim() && tTicker.trim() && tStart && !busy;

  const registerTicker = async () => {
    setTickerEcho('');
    const r = await apiSend('/api/benchmarks/series', 'POST', {
      procode: tProcode.trim().toUpperCase(), name: tName.trim(), parsekyable: tTicker.trim(),
      default_start_date: tStart, entity_type: tType,
    });
    if (!r.ok) { setTickerEcho({ ok: false, text: r.data.detail }); return; }
    const s = r.data;
    setTickerEcho({
      ok: true,
      text: s.created
        ? `${s.procode} (${s.ticker}) registered, history pending: the Bloomberg machine fetches it on its next backfill run.`
        : `${s.procode} was already registered (${STATUS[s.status] || s.status}).`,
    });
    if (s.created) { setTProcode(''); setTName(''); setTTicker(''); }
    // Show it where it will be picked from.
    setQuery(s.procode);
    const j = await apiGet(`/api/benchmarks/series?q=${encodeURIComponent(s.procode)}`).catch(() => null);
    if (j) setResults(j.series || []);
  };

  const weightSum = constituents.reduce((a, c) => a + (Number(c.weight) || 0), 0);
  const sumOk = Math.abs(weightSum - 1) < 1e-6 || Math.abs(weightSum - 100) < 1e-4;
  const canSave = !!current && constituents.length > 0 && sumOk && !!effectiveFrom
    && reason.trim().length > 0 && !busy;

  // Loads the latest version's basket into the form, to adjust and save as
  // a new version - the only way to "edit" an append-only definition.
  const loadLatest = () => {
    if (!latest) return;
    setConstituents(latest.constituents.map((c) => ({
      label: c.label, series_id: c.series_id,
      detail: `${c.field} · ${c.source} · ${c.procode}`,
      weight: String(+(c.weight * 100).toFixed(4)),
      fx: c.fx_series_id ? { series_id: c.fx_series_id, label: c.fx_procode } : null,
      fxDivisor: c.fx_divisor_series_id
        ? { series_id: c.fx_divisor_series_id, label: c.fx_divisor_procode } : null,
    })));
    setSaveEcho({ ok: true, text: `Basket of version ${latest.version_id} loaded into the editor; saving creates a new version.` });
  };

  const materialize = async (procode, label) => {
    const r = await apiSend(`/api/benchmarks/${encodeURIComponent(procode)}/materialize`, 'POST');
    if (!r.ok) { setSaveEcho({ ok: false, text: r.data.detail }); return; }
    setSaveEcho({ ok: true, text: `Rebuilding ${label}…` });
    start(r.data.action, onTaskDone((t) => {
      loadList();
      setSaveEcho(t.error
        ? { ok: false, text: `The rebuild failed and the previous series is intact: ${t.error}` }
        : { ok: true, text: `${label} rebuilt from its versions.` });
    }));
  };

  const saveVersion = async () => {
    if (!current) return;
    setSaveEcho('');
    const body = {
      effective_from: effectiveFrom,
      ...savedRebalancing(rebalance, latest),
      change_type: changeType,
      reason: reason.trim(),
      support_doc: supportDoc.trim() || null,
      recorded_by: recordedBy.trim() || null,
      supersedes_version_id: latest ? latest.version_id : null,
      constituents: constituents.map((c) => ({
        label: c.label, series_id: c.series_id, weight: Number(c.weight),
        fx_series_id: c.fx ? c.fx.series_id : null,
        fx_divisor_series_id: c.fxDivisor ? c.fxDivisor.series_id : null,
      })),
    };
    const r = await apiSend(`/api/benchmarks/${encodeURIComponent(current.procode)}/versions`, 'POST', body);
    if (!r.ok) { setSaveEcho({ ok: false, text: r.data.detail }); return; }
    setReason(''); setSupportDoc('');
    loadVersions(current.procode);
    setSaveEcho({ ok: true, text: `Version ${r.data.version_id} saved, effective from ${fDate(effectiveFrom)}.` });
    await materialize(current.procode, current.display_name);
  };

  // ---- removing one version ----
  // The version whose row shows the removal question, null when none. The
  // server removes it and rebuilds from the ones that remain in one
  // transaction: a rebuild that fails leaves everything as it was.
  const [removingVersion, setRemovingVersion] = useState(null);
  const [versionEcho, setVersionEcho] = useState('');
  useEffect(() => { setRemovingVersion(null); setVersionEcho(''); }, [selected]);
  const removeVersion = async (v) => {
    if (!current) return;
    setRemovingVersion(null);
    const { procode, display_name: label } = current;
    const r = await apiSend(
      `/api/benchmarks/${encodeURIComponent(procode)}/versions/${v.version_id}`, 'DELETE');
    if (!r.ok) { setVersionEcho({ ok: false, text: r.data.detail }); return; }
    setVersionEcho({ ok: true, text: `Removing version ${v.version_id} and rebuilding ${label}…` });
    start(r.data.action, onTaskDone((t) => {
      loadList();
      loadVersions(procode);
      setVersionEcho(t.error
        ? { ok: false, text: `Version ${v.version_id} was not removed and the series is intact: ${t.error}` }
        : { ok: true, text: `Version ${v.version_id} removed; ${label} rebuilt from the versions that remain.`
          + (t.result?.tracking_error_removed
            ? ` ${nInt(t.result.tracking_error_removed)} tracking error row(s) from ${fDate(t.result.tracking_error_from)} on were computed with it and went too: the scheduled run computes them again, or run the history from Risk.`
            : '') });
    }));
  };

  // Changelog rows of one version, by series, for the marks in the history.
  const changesOf = (versionId) => {
    const out = {};
    changelog.filter((r) => r.version_id === versionId).forEach((r) => { out[r.series_id] = r; });
    return out;
  };

  return (
    <>
      {/* ===== a · which exist ===== */}
      <div className="panel">
        <div className="panel-title">Declared benchmarks</div>
        <p className="page-sub">Every composite index is a portfolio with its level series.
          Declaring it names it, assigns it to a house fund (it appears in that fund's return
          tables, in the SPP Panel) and registers its series; its basket is defined by
          <b> versions</b>, in the editor below.</p>

        <div className="table-wrap">
          <table>
            <thead><tr><th>Code</th><th>Name</th><th>Fund</th><th className="num">Versions</th>
              <th className="num">Days computed</th><th>From</th><th>To</th><th className="num">Last level</th><th /></tr></thead>
            <tbody>
              {list === null && <tr><td colSpan={9} className="dim">Loading…</td></tr>}
              {list && !list.length && <tr><td colSpan={9} className="dim">No benchmark declared yet.</td></tr>}
              {(list || []).map((b) => (
                <tr key={b.procode} style={b.procode === selected ? { fontWeight: 700 } : undefined}>
                  <td className="mono">{b.procode}</td>
                  <td>{b.display_name}</td>
                  <td className={b.fund == null ? 'neg' : ''}>{b.fund == null ? 'unassigned' : `Fund ${b.fund}`}</td>
                  <td className="num">{nInt(b.versions)}</td>
                  <td className={`num ${b.points ? '' : 'dim'}`}>{b.points ? nInt(b.points) : 'not computed'}</td>
                  <td>{fDate(b.from)}</td>
                  <td>{fDate(b.to)}</td>
                  <td className="num">{b.last_level == null ? '—'
                    : b.last_level.toLocaleString('es-PE', { minimumFractionDigits: 2, maximumFractionDigits: 4 })}</td>
                  <td className="num" style={{ whiteSpace: 'nowrap' }}>
                    {/* Removal asks twice: the first click only opens the
                        question, in the row, with what goes; nothing is sent
                        until "Yes, remove". */}
                    {deleting === b.procode ? (
                      <span className="bm-confirm">
                        Remove {b.display_name}, its {nInt(b.versions)} version{b.versions === 1 ? '' : 's'}
                        {b.points ? `, ${nInt(b.points)} computed days` : ''} and the tracking error
                        history measured against it? There is no undo.
                        <button type="button" className="btn active" disabled={busy}
                          onClick={() => removeBenchmark(b)}>Yes, remove</button>
                        <button type="button" className="btn" onClick={() => setDeleting('')}>Cancel</button>
                      </span>
                    ) : (
                      <button type="button" className="btn" disabled={busy} title="Remove this benchmark"
                        onClick={() => { setDeleting(b.procode); setCreateEcho(''); }}>Remove</button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <div className="controls spp-controls" style={{ marginTop: 12 }}>
          <div className="field" style={{ flex: '0 1 220px' }}>
            <label htmlFor="b-procode">Code (procode)</label>
            <input id="b-procode" className="date-input mono" placeholder="e.g. SPP_BENCH_F2"
              value={newProcode} onChange={(e) => setNewProcode(e.target.value)} /></div>
          <div className="field" style={{ flex: '1 1 260px' }}>
            <label htmlFor="b-name">Name</label>
            <input id="b-name" className="date-input" placeholder="e.g. Global balanced 60/40"
              value={newName} onChange={(e) => setNewName(e.target.value)} /></div>
          <div className="field"><label>Benchmark of {houseName || 'the house'}</label>
            <SppSeg items={funds.map((f) => [`Fund ${f}`, f])} value={newFund} onChange={setNewFund} /></div>
          <div className="field"><label aria-hidden="true">&nbsp;</label>
            <button className="btn primary" disabled={!newProcode.trim() || !newName.trim() || newFund == null || busy}
              title={newFund == null ? 'Pick the fund this is the benchmark of' : undefined}
              onClick={createBenchmark}>
              {(list || []).some((b) => b.procode === newProcode.trim().toUpperCase()) ? 'Rename' : 'Declare benchmark'}</button></div>
        </div>
        <Echo echo={createEcho} />
      </div>

      {/* ===== b · the versioned definition ===== */}
      <div className="spp-two-up bm-editor-split">
        <div className="panel">
          <div className="panel-title">New version of "{current?.display_name || '—'}"</div>
          <p className="page-sub">The basket is <b>append-only</b>: changing weights or constituents
            edits nothing, it creates a new version from its effective date, with a reason.
            Rebalancing is <b>manual</b> (the weights are struck on that date and drift with
            prices until the next version, which is the one that rebalances), <b>daily</b> (the
            weights are restored every day: each day's return is the weighted sum of the
            constituents' returns) or <b>monthly, quarterly or semiannual</b> (the weights are
            restored on the first day of each period and drift in between). A new version starts
            from the choice of the latest one. Levels are rebuilt from the first
            version (base 100) and never loaded by hand.</p>

          <div className="controls spp-controls">
            <div className="field"><label>Benchmark</label>
              <SppSeg items={(list || []).map((b) => [b.display_name, b.procode])}
                value={selected} onChange={setSelected} /></div>
          </div>
          <div className="controls spp-controls" style={{ marginTop: 8 }}>
            <div className="field"><label htmlFor="v-from">Effective from</label>
              <input id="v-from" className="date-input" type="date" value={effectiveFrom}
                onChange={(e) => setEffectiveFrom(e.target.value)} /></div>
            <div className="field"><label htmlFor="v-type">Change type</label>
              <select id="v-type" className="select" value={changeType}
                disabled={!versions.length}
                onChange={(e) => setChangeType(e.target.value)}>
                {Object.entries(CHANGE_TYPES)
                  .filter(([k]) => (versions.length ? k !== 'initial' : k === 'initial'))
                  .map(([k, label]) => <option key={k} value={k}>{label}</option>)}
              </select></div>
            <div className="field"><label>Rebalancing</label>
              {/* One more choice only when the latest version carries a method
                  the buttons do not cover: it is the one a new version keeps. */}
              <SppSeg items={[...REBALANCING_CHOICES,
                ...(rebalancingOf(latest) === 'keep' ? [[capital(rebalancingName(latest)), 'keep']] : [])]}
                value={rebalance} onChange={setRebalance} /></div>
          </div>
          {latest && rebalance !== rebalancingOf(latest) && (
            <p className="page-sub dim" style={{ margin: '6px 0 0' }}>
              This changes how the benchmark is rebalanced from the effective date on (it is {rebalancingName(latest)} today):
              "Methodology change" is the change type that says so.</p>
          )}
          <div className="controls spp-controls" style={{ marginTop: 8 }}>
            <div className="field" style={{ flex: '1 1 320px' }}>
              <label htmlFor="v-reason">Reason (required)</label>
              <input id="v-reason" className="date-input" placeholder="e.g. Quarterly committee: overweight equities"
                value={reason} onChange={(e) => setReason(e.target.value)} /></div>
            <div className="field" style={{ flex: '1 1 200px' }}>
              <label htmlFor="v-doc">Supporting document</label>
              <input id="v-doc" className="date-input" placeholder="network path (optional)"
                value={supportDoc} onChange={(e) => setSupportDoc(e.target.value)} /></div>
            <div className="field" style={{ flex: '0 1 160px' }}>
              <label htmlFor="v-by">Recorded by</label>
              <input id="v-by" className="date-input" placeholder="initials"
                value={recordedBy} onChange={(e) => setRecordedBy(e.target.value)} /></div>
          </div>
          {latest && (
            <p className="page-sub dim" style={{ marginTop: 6 }}>
              Supersedes version {latest.version_id} (effective from {fDate(latest.effective_from)}).
              {' '}<button type="button" className="btn" style={{ marginLeft: 6 }} onClick={loadLatest}>
                Load its basket into the editor</button>
            </p>
          )}

          <div className="controls" style={{ marginTop: 10 }}>
            <input className="date-input" placeholder="Search series (code, ticker, name, ISIN)…"
              aria-label="Search series"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                // No text, no list: the results of a search that is no
                // longer on screen would only be in the way.
                if (!e.target.value.trim()) setResults(null);
              }}
              onKeyDown={(e) => e.key === 'Enter' && query.trim() && searchSeries()} />
            <button className="btn" disabled={!query.trim()} onClick={searchSeries}>Search</button>
          </div>
          {results && (
            <div className="table-wrap" style={{ marginTop: 8 }}>
              <table><tbody>
                {visibleResults.map((s) => (
                  <tr key={s.series_id}>
                    <td className="mono">{s.label}</td>
                    <td className="dim">{s.detail}</td>
                    <td className={s.points ? 'dim' : 'neg'}>
                      {s.points ? `${fDate(s.from)} – ${fDate(s.to)} · ${nInt(s.points)} prices` : 'no prices yet'}
                    </td>
                    <td><button className="btn" onClick={() => addConstituent(s)}>+ Add</button></td>
                  </tr>
                ))}
                {!results.length && <tr><td className="dim">No results. A ticker the pipelines do not carry yet is registered below.</td></tr>}
              </tbody></table>
            </div>
          )}
          {results && <ShowMoreResults label="series found" />}

          <details className="spp-collapsible">
            <summary>Ticker not there? Register it from Bloomberg</summary>
            <p className="page-sub dim" style={{ marginTop: 4 }}>It is added to the database registry
              as a daily PX_LAST series, history pending. This dashboard does not talk to Bloomberg: the
              machine with the terminal fetches the history on its next backfill run and sets it active.</p>
            <div className="controls spp-controls">
              <div className="field" style={{ flex: '0 1 150px' }}>
                <label htmlFor="t-procode">Code</label>
                <input id="t-procode" className="date-input mono" placeholder="SPY_US"
                  value={tProcode} onChange={(e) => setTProcode(e.target.value)} /></div>
              <div className="field" style={{ flex: '1 1 200px' }}>
                <label htmlFor="t-name">Name</label>
                <input id="t-name" className="date-input" placeholder="SPDR S&P 500 ETF"
                  value={tName} onChange={(e) => setTName(e.target.value)} /></div>
              <div className="field" style={{ flex: '0 1 190px' }}>
                <label htmlFor="t-ticker">Bloomberg ticker</label>
                <input id="t-ticker" className="date-input mono" placeholder="SPY US Equity"
                  value={tTicker} onChange={(e) => setTTicker(e.target.value)} /></div>
              <div className="field"><label htmlFor="t-type">Type</label>
                <select id="t-type" className="select" value={tType} onChange={(e) => setTType(e.target.value)}>
                  {Object.entries(ENTITY_TYPES).map(([k, label]) => <option key={k} value={k}>{label}</option>)}
                </select></div>
              <div className="field"><label htmlFor="t-start">History from</label>
                <input id="t-start" className="date-input" type="date" value={tStart}
                  onChange={(e) => setTStart(e.target.value)} /></div>
              <div className="field"><label aria-hidden="true">&nbsp;</label>
                <button className="btn" disabled={!canRegister} onClick={registerTicker}>Register</button></div>
            </div>
            <Echo echo={tickerEcho} />
          </details>

          <div className="table-wrap" style={{ marginTop: 10 }}>
            <table>
              <thead><tr><th>Constituent</th><th>Series</th><th className="num">Weight</th>
                <th>Conversion (optional)</th><th></th></tr></thead>
              <tbody>
                {constituents.length ? constituents.map((c, i) => (
                  <tr key={c.series_id}>
                    <td className="mono">{c.label}</td>
                    <td className="dim">{c.detail}{c.points === 0 && <> · <b className="neg">no prices</b></>}</td>
                    <td className="num">
                      <input className="date-input" type="number" min="0" step="0.01"
                        style={{ width: 90 }} value={c.weight} aria-label={`Weight of ${c.label}`}
                        onChange={(e) => setConstituents(
                          constituents.map((x, j) => (j === i ? { ...x, weight: e.target.value } : x)))} />
                    </td>
                    <td className="bm-conv">
                      <SeriesPicker sign="×" label={`Multiply ${c.label} by`} value={c.fx}
                        exclude={[c.series_id, c.fxDivisor?.series_id]}
                        onChange={(v) => setConstituents(
                          constituents.map((x, j) => (j === i ? { ...x, fx: v } : x)))} />
                      <SeriesPicker sign="÷" label={`Divide ${c.label} by`} value={c.fxDivisor}
                        exclude={[c.series_id, c.fx?.series_id]}
                        onChange={(v) => setConstituents(
                          constituents.map((x, j) => (j === i ? { ...x, fxDivisor: v } : x)))} />
                    </td>
                    <td><button className="btn danger"
                      onClick={() => setConstituents(constituents.filter((_, j) => j !== i))}>Remove</button></td>
                  </tr>
                )) : <tr><td colSpan={5} className="dim">Search series and add them to the basket.</td></tr>}
              </tbody>
            </table>
          </div>
          <p className="page-sub dim">Conversion: the constituent's price is multiplied by the × series
            and divided by the ÷ series, each read at its last quote on or before the date. Only ÷ is
            1 / series (a rate quoted the other way); both is a ratio of two series. Leave both empty
            for no conversion.</p>
          <p className="page-sub">Sum of weights: <b className={sumOk ? 'pos' : 'neg'}>
            {weightSum.toLocaleString('es-PE', { maximumFractionDigits: 4 })}</b> (must be 1 or 100)</p>

          <div className="controls">
            <button className="btn primary" disabled={!canSave} onClick={saveVersion}
              title={reason.trim() ? undefined : 'Write the reason for the version'}>
              Save version and rebuild</button>
            <button className="btn" disabled={!current || !versions.length || busy}
              onClick={() => materialize(current.procode, current.display_name)}>
              Rebuild "{current?.display_name || '—'}"</button>
          </div>
          <Echo echo={saveEcho} />
          {/* The materialization runs in the shared task; its trail shows here. */}
          {task && <Log task={task} />}
        </div>

        <div className="panel">
          <BasketPreview preview={preview} empty={!constituents.length} />
          <div className="panel-title">Computed series</div>
          <p className="page-sub">
            {current?.points
              ? `${nInt(current.points)} dates · ${fDate(current.from)} to ${fDate(current.to)} · last level ${
                current.last_level.toLocaleString('es-PE', { minimumFractionDigits: 2, maximumFractionDigits: 4 })}`
              : 'No computed series yet: save a version and rebuild.'}
            {current?.points > 0 && declaredFrom && current.from > declaredFrom
              ? ` Declared from ${fDate(declaredFrom)}, built from ${fDate(current.from)}: the first date every series of the basket has data.`
              : ''}
          </p>
          {current?.points > 0 && (
            <div className="controls" style={{ marginBottom: 12 }}>
              <a className="btn" href={apiUrl(`/api/benchmarks/${encodeURIComponent(current.procode)}/export`)}>
                ↓ Download the series · XLSX</a>
            </div>
          )}

          <div className="panel-title">Version history</div>
          <p className="page-sub">Each version holds from its date until the next; of two with the
            same date, the last one saved holds. A change is another version that says which one it
            supersedes and why. A version saved by mistake can be removed: the index is then rebuilt
            from the ones that remain.</p>
          <Echo echo={versionEcho} />
          {versions.length ? [...versions].reverse().map((v) => {
            const changes = changesOf(v.version_id);
            const dropped = Object.values(changes).filter((r) => r.change === 'dropped');
            return (
              <div key={v.version_id} style={{ marginBottom: 14 }}>
                <div className="panel-title" style={{ fontSize: 13, display: 'flex', gap: 10,
                  alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap' }}>
                  <span>Version {v.version_id} · from {fDate(v.effective_from)} · {CHANGE_TYPES[v.change_type] || v.change_type}</span>
                  {/* Asks twice, as the removal of a benchmark does. The only
                      version cannot go: the benchmark would have no basket. */}
                  {versions.length > 1 && (removingVersion === v.version_id ? (
                    <span className="bm-confirm">
                      Remove version {v.version_id} and rebuild? There is no undo.
                      <button type="button" className="btn active" disabled={busy}
                        onClick={() => removeVersion(v)}>Yes, remove</button>
                      <button type="button" className="btn" onClick={() => setRemovingVersion(null)}>Cancel</button>
                    </span>
                  ) : (
                    <button type="button" className="btn" disabled={busy} title="Remove this version"
                      onClick={() => { setRemovingVersion(v.version_id); setVersionEcho(''); }}>Remove</button>
                  ))}
                </div>
                <p className="page-sub" style={{ margin: '2px 0 6px' }}>
                  <b>{v.reason}</b>
                  {' · '}{METHOD_LABELS[v.method] || v.method}
                  {v.rebalance_frequency ? ` (${FREQUENCY_LABELS[v.rebalance_frequency] || v.rebalance_frequency})` : ''}
                  {v.supersedes_version_id ? ` · supersedes ${v.supersedes_version_id}` : ''}
                  {' · recorded '}{fTime(v.created_at)}{v.recorded_by ? ` by ${v.recorded_by}` : ''}
                  {v.support_doc ? <> · <span className="mono">{v.support_doc}</span></> : null}
                </p>
                <Report rows={[
                  ...v.constituents.map((c) => {
                    const ch = changes[c.series_id];
                    const mark = ch ? CHANGE_MARK[ch.change] : '';
                    const before = ch && ch.change === 'reweighted' ? ` (was ${pctOf(ch.weight_before)})` : '';
                    return [`${c.label}${conversionOf(c)}${mark ? ` · ${mark}` : ''}`,
                      `${pctOf(c.weight)}${before}`];
                  }),
                  ...dropped.map((r) => [`${r.label} · ${CHANGE_MARK.dropped}`, `was ${pctOf(r.weight_before)}`]),
                ]} />
              </div>
            );
          }) : <p className="page-sub dim">No versions yet.</p>}
        </div>
      </div>
    </>
  );
}
