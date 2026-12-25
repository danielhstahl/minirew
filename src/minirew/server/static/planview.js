/*
  planview.js - the optimiser screen's view model: plan.json in, rows and chips out.

  Why a file of pure functions for one panel? Because the numbers on this screen are the
  numbers someone is about to flash into a DSP, and "the page looked right" is not a check.
  Everything that decides what a row *means* - is this filter a cut or a boost, how much
  headroom does this plan spend, which artefact is the Flex HT preset, does the re-measured
  curve agree with the prediction - lives here, where node can run it
  (`scripts/dev/web_js_checks.js`, asserted in `tests/test_web_js.py`) without a browser.

  `ui.js` does DOM; this does arithmetic. Neither knows the other's business.
*/
(function (global) {
  'use strict';

  /** Artefact kinds the download row offers, and what to call them on the button. */
  const ARTEFACT_LABELS = {
    plan: 'plan.json',
    report: 'report.md',
    html: 'report.html',
    xml: 'Flex HT .xml',
    preset: 'Flex HT .xml',
    verification: 'verification.json',
    meta: 'meta.json'
  };

  /** What the constraint form posts, in the API's spelling. */
  const CONSTRAINT_FIELDS = [
    'max_filters',
    'cut_only',
    'min_frequency_hz',
    'max_frequency_hz',
    'target',
    'smoothing',
    'position',
    'channels'
  ];

  function number(value) {
    if (value === null || value === undefined || value === '') return null;
    const parsed = Number(value);
    return isFinite(parsed) ? parsed : null;
  }

  function fixed(value, digits) {
    const n = number(value);
    return n === null ? '-' : n.toFixed(digits === undefined ? 1 : digits);
  }

  function signedFixed(value, digits) {
    const n = number(value);
    if (n === null) return '-';
    return (n >= 0 ? '+' : '') + n.toFixed(digits === undefined ? 1 : digits);
  }

  // -------------------------------------------------------------- the plan's summary

  /** `plan` is one `OptimizerPlan` document (the `plan` block of `GET /api/plans/{id}`). */
  function totals(plan) {
    const derived = { channels: 0, filters: 0, total_cut_db: 0, total_boost_db: 0 };
    const rows = (plan && plan.channels) || [];
    rows.forEach(function (entry) {
      derived.channels += 1;
      const filters = entry.peq || [];
      derived.filters += filters.length;
      filters.forEach(function (filter) {
        const gain = number(filter.gain_db) || 0;
        if (gain < 0) derived.total_cut_db += gain;
        else derived.total_boost_db += gain;
      });
    });
    const given = (plan && plan.totals) || {};
    return {
      channels: number(given.channels) === null ? derived.channels : number(given.channels),
      filters: number(given.filters) === null ? derived.filters : number(given.filters),
      total_cut_db: number(given.total_cut_db) === null
        ? round(derived.total_cut_db, 2) : number(given.total_cut_db),
      total_boost_db: number(given.total_boost_db) === null
        ? round(derived.total_boost_db, 2) : number(given.total_boost_db),
      worst_rms_after_db: number(given.worst_rms_after_db)
    };
  }

  /**
   * Headroom, which is what "how much did this EQ cost" actually means.
   *
   * Cut is free (the trim absorbs it); *boost* is what you cannot play any more before the
   * amp clips, and `optimizer.max_total_gain_db` is the cap the writer refuses to cross.
   * `used_pct` is against that cap, so a plan at 100 % is one the device would reject.
   */
  function headroom(plan) {
    const sum = totals(plan);
    const cap = number(((plan || {}).limits || {}).max_total_gain_db);
    const boost = Math.abs(number(sum.total_boost_db) || 0);
    return {
      boost_db: boost,
      cut_db: Math.abs(number(sum.total_cut_db) || 0),
      cap_db: cap,
      used_pct: cap ? Math.round((boost / cap) * 100) : 0,
      over: cap !== null && boost > cap + 1e-9,
      worst_rms_after_db: sum.worst_rms_after_db
    };
  }

  /** The chips on top of the plan: what it covers and what it costs. */
  function summary(plan) {
    const sum = totals(plan);
    const space = headroom(plan);
    const target = (plan || {}).target || {};
    return [
      { label: 'channels', value: String(sum.channels) },
      { label: 'filters', value: String(sum.filters) },
      { label: 'cut', value: signedFixed(sum.total_cut_db, 2) + ' dB' },
      {
        label: 'boost', value: signedFixed(sum.total_boost_db, 2) + ' dB',
        kind: space.over ? 'bad' : (space.boost_db > 0 ? 'warn' : 'ok')
      },
      { label: 'headroom used', value: cap(capOf(space)) },
      { label: 'worst post-EQ RMS', value: fixed(sum.worst_rms_after_db, 2) + ' dB' },
      { label: 'target', value: String(target.name || target.kind || '-') },
      { label: 'smoothing', value: String(target.smoothing || (plan || {}).smoothing || '-') }
    ];
  }

  function capOf(space) {
    return space.cap_db === null ? null : space.used_pct + '% of ' + fixed(space.cap_db, 0) + ' dB';
  }

  function cap(value) {
    return value === null || value === undefined ? '-' : String(value);
  }

  // ------------------------------------------------------------- constraints, echoed

  /** The `constraints` block as chips (`asked` is the request, the rest is what was used). */
  function constraintChips(constraints) {
    const given = constraints || {};
    return [
      {
        label: 'filters/output',
        value: String(given.max_filters_per_output)
      },
      {
        label: 'cut-only',
        value: given.cut_only ? 'yes' : 'no',
        kind: given.cut_only ? 'ok' : 'warn'
      },
      {
        label: 'band',
        value: hzText(given.min_frequency_hz) + '\u2013' + hzText(given.max_frequency_hz) + ' Hz'
      },
      { label: 'total gain cap', value: fixed(given.max_total_gain_db, 1) + ' dB' },
      { label: 'gain step', value: fixed(given.gain_step_db, 1) + ' dB' },
      { label: 'sub pair', value: given.with_multisub ? 'one PEQ' : 'per leg' }
    ];
  }

  function hzText(value) {
    const n = number(value);
    if (n === null) return '?';
    return n >= 1000 ? String(Math.round(n / 1000) ) + 'k' : String(Math.round(n));
  }

  // ------------------------------------------------------------------ one channel

  /** Every channel of a plan, flattened to what a card draws. */
  function channels(plan) {
    return ((plan || {}).channels || []).map(function (entry) {
      const filters = filtersOf(entry);
      const metrics = entry.metrics || {};
      return {
        channel: entry.channel,
        output: entry.output,
        class: entry['class'],
        group: entry.group,
        gain_db: number(entry.gain_db),
        delay_ms: number(entry.delay_ms),
        n_filters: filters.length,
        filters: filters,
        cut_db: round(filters.reduce(function (sum, f) { return sum + (f.gain_db < 0 ? f.gain_db : 0); }, 0), 2),
        boost_db: round(filters.reduce(function (sum, f) { return sum + (f.gain_db > 0 ? f.gain_db : 0); }, 0), 2),
        rms_before_db: number(metrics.rms_before_db),
        rms_after_db: number(metrics.rms_after_db),
        max_after_db: number(metrics.max_after_db),
        band_hz: metrics.band_hz || ((entry.target || {}).band_hz),
        crossover: crossoverText(entry),
        spl: entry.spl || {},
        target: entry.target || {},
        curves: entry.curves || {},
        warnings: entry.warnings || [],
        notes: entry.notes || []
      };
    });
  }

  /**
   * The chosen filters, each labelled cut or boost.
   *
   * `purpose` is the plan's own word (the fitter knows whether it was chasing a dip or a
   * peak); the sign of the gain decides the label, because that is what headroom cares about
   * and what the device stores.
   */
  function filtersOf(entry) {
    return (((entry || {}).peq) || []).map(function (filter, index) {
      const gain = number(filter.gain_db) || 0;
      return {
        index: index + 1,
        freq_hz: number(filter.freq_hz),
        q: number(filter.q),
        gain_db: gain,
        type: filter.type || 'PK',
        purpose: filter.purpose || '',
        kind: gain < 0 ? 'cut' : (gain > 0 ? 'boost' : 'flat'),
        label: hzText(filter.freq_hz) + ' Hz ' + signedFixed(gain, 2) + ' dB Q' + fixed(filter.q, 2)
      };
    });
  }

  function crossoverText(entry) {
    const crossover = entry && entry.crossover;
    if (!crossover) return '';
    const low = number(crossover.cutoff_hz);
    const family = crossover.family || '';
    const order = crossover.order || '';
    if (low === null) return crossover.role || '';
    return family + order + ' @ ' + hzText(low) + ' Hz';
  }

  // --------------------------------------------------- the four-curve plot of a card

  /**
   * The series for one channel card.
   *
   * `verified` is that channel's row from a verification record (or null).  Without it the
   * card is the plan's promise: measured, target, predicted. With it the card is the whole
   * loop: the measured post-EQ curve joins the same axes, which is the before/after the
   * ticket asks for, on one plot instead of two.
   */
  function seriesOf(row, verified) {
    const curves = ((row || {}).curves) || {};
    const planned = (verified && verified.curves && verified.curves.planned) || curves;
    const series = [
      { name: 'measured', freqs: planned.freqs, db: planned.measured_db },
      { name: 'target', freqs: planned.freqs, db: planned.target_db },
      { name: 'predicted post-EQ', freqs: planned.freqs, db: planned.corrected_db }
    ];
    const post = verified && verified.curves && verified.curves.post_eq;
    if (post) {
      series.push({ name: 'measured post-EQ', freqs: post.freqs, db: post.measured_db });
    }
    const colors = (global.minirew && global.minirew.plot && global.minirew.plot.SERIES_COLORS) ||
      ['#58b7ff', '#ffcc5c', '#46c98b', '#ff8fb1'];
    const dashes = (global.minirew && global.minirew.plot && global.minirew.plot.SERIES_DASHES) ||
      [[], [6, 3], [], [2, 3]];
    return series
      .filter(function (item) { return item.freqs && item.db; })
      .map(function (item, index) {
        return {
          name: item.name,
          freqs: item.freqs,
          db: item.db,
          color: colors[index % colors.length],
          dash: dashes[index % dashes.length]
        };
      });
  }

  // --------------------------------------------------------------------- downloads

  /**
   * Group the artefact rows into what the download row needs.
   *
   * `rew` and `plot` are per channel, so they come back as lists; the fixed kinds are single
   * entries or absent (no template, no XML - that absence is information, so it stays absent
   * rather than becoming a dead button).
   */
  function artefacts(rows) {
    const out = { plan: null, report: null, html: null, xml: null, verification: null,
      rew: [], plots: [], other: [] };
    (rows || []).forEach(function (row) {
      const kind = String(row.kind || '');
      if (kind === 'rew' || kind.indexOf('rew:') === 0) out.rew.push(row);
      else if (kind === 'plot' || kind.indexOf('plot:') === 0) out.plots.push(row);
      else if (kind === 'preset') { if (!out.xml) out.xml = row; }
      else if (Object.prototype.hasOwnProperty.call(out, kind)) out[kind] = row;
      else out.other.push(row);
    });
    return out;
  }

  /** The download buttons: `[{'kind', 'name', 'label', 'row'}]`, in the order a person wants. */
  function downloadLinks(rows) {
    const grouped = artefacts(rows);
    const links = [];
    ['plan', 'report', 'html', 'xml', 'verification'].forEach(function (kind) {
      if (grouped[kind]) {
        links.push({
          kind: kind, name: grouped[kind].download_name, label: ARTEFACT_LABELS[kind] || kind,
          row: grouped[kind]
        });
      }
    });
    grouped.rew.forEach(function (row) {
      links.push({
        kind: 'rew', name: row.download_name,
        label: 'REW ' + row.kind.split(':')[1], row: row
      });
    });
    return links;
  }

  // ------------------------------------------------------------------- verification

  /** The rows of a verification record, keyed by channel (the card lookups its own row). */
  function verificationRows(record) {
    const byChannel = {};
    ((record || {}).rows || []).forEach(function (row) { byChannel[row.channel] = row; });
    return { byChannel: byChannel, list: (record || {}).rows || [], summary: (record || {}).summary || {} };
  }

  /**
   * A verdict as the console colours it. `kind` is the server's own word (`ok`/`bad`/`warn`)
   * and `text` is the sentence a human reads, so a new verdict on the server degrades to a
   * neutral chip here instead of a crash.
   */
  function verdict(verdictName) {
    const known = {
      'as-planned': { kind: 'ok', text: 'the EQ delivered what the plan predicted' },
      better: { kind: 'ok', text: 'closer to the target than the plan claimed' },
      worse: { kind: 'bad', text: 'further from the target than the plan predicted' },
      'no-fit': { kind: 'warn', text: 'this channel was not equalised, so nothing to check' },
      unverified: { kind: 'warn', text: 'no comparison available' }
    };
    return known[String(verdictName)] || { kind: 'warn', text: String(verdictName || 'unverified') };
  }

  /** One verification row as the strip of numbers under the plot. */
  function verdictNumbers(row) {
    if (!row) return [];
    return [
      'measured ' + fixed(row.rms_measured_db, 2) + ' dB',
      'predicted ' + fixed(row.rms_predicted_db, 2) + ' dB',
      'measured post-EQ ' + fixed(row.rms_measured_post_eq_db, 2) + ' dB',
      'promise kept ' + signedFixed(negate(row.delta_db), 2) + ' dB',
      'delivered ' + signedFixed(row.delivered_db, 2) + ' dB'
    ];
  }

  function negate(value) {
    const n = number(value);
    return n === null ? null : -n;
  }

  // ----------------------------------------------------------- forms -> request body

  /**
   * The `POST /api/optimize` body from the constraint form's raw values.
   *
   * Empty strings and nulls are *left out*, not sent as zero: the API reads an absent field
   * as "use the operator config", and a `min_frequency_hz: 0` would be both a 422 and a lie
   * about what the operator typed.
   */
  function optimizeBody(values) {
    const given = values || {};
    const body = {};
    const session = given.session_id || given.session;
    if (session) body.session_id = session;
    if (given.plan_id) body.plan_id = given.plan_id;
    putNumber(body, 'max_filters', given.max_filters);
    putNumber(body, 'min_frequency_hz', given.min_frequency_hz);
    putNumber(body, 'max_frequency_hz', given.max_frequency_hz);
    if (given.cut_only !== undefined && given.cut_only !== null && given.cut_only !== '') {
      body.cut_only = given.cut_only === true || given.cut_only === 'true' || given.cut_only === 'on';
    }
    if (given.with_multisub !== undefined && given.with_multisub !== null && given.with_multisub !== '') {
      body.with_multisub = given.with_multisub === true || given.with_multisub === 'true' ||
        given.with_multisub === 'on';
    }
    if (given.plots !== undefined && given.plots !== null && given.plots !== '') {
      body.plots = given.plots === true || given.plots === 'true' || given.plots === 'on';
    }
    ['smoothing', 'position', 'target', 'template', 'template_xml'].forEach(function (key) {
      if (given[key]) body[key] = given[key];
    });
    if (given.channels && given.channels.length) body.channels = given.channels;
    return body;
  }

  /** The `POST /api/plans/{id}/verify` body (the session is the only required field). */
  function verifyBody(values) {
    const given = values || {};
    const body = {};
    const session = given.session_id || given.session;
    if (session) body.session_id = session;
    putNumber(body, 'tolerance_db', given.tolerance_db);
    ['smoothing', 'position'].forEach(function (key) {
      if (given[key]) body[key] = given[key];
    });
    if (given.channels && given.channels.length) body.channels = given.channels;
    return body;
  }

  function putNumber(body, key, value) {
    const n = number(value);
    if (n !== null) body[key] = n;
  }

  /**
   * Why a constraint form cannot be sent yet, as sentences (`[]` means send it).
   *
   * Cheap to check and worth it: a 422 from the server for a band the other way round is
   * correct but arrives after a round trip, and the box that was wrong is already off screen.
   */
  function constraintProblems(values) {
    const given = values || {};
    const problems = [];
    if (!given.session_id && !given.session) problems.push('pick a measured session to plan from.');
    const low = number(given.min_frequency_hz);
    const high = number(given.max_frequency_hz);
    if (low !== null && high !== null && low >= high) {
      problems.push('the frequency range wants its low number first.');
    }
    const filters = number(given.max_filters);
    if (filters !== null && (filters < 0 || filters > 64)) {
      problems.push('filter count has to be between 0 and 64.');
    }
    return problems;
  }

  function round(value, digits) {
    const factor = Math.pow(10, digits || 2);
    return Math.round(value * factor) / factor;
  }

  const planview = {
    ARTEFACT_LABELS: ARTEFACT_LABELS,
    CONSTRAINT_FIELDS: CONSTRAINT_FIELDS,
    artefacts: artefacts,
    bandwidth: hzText,
    channels: channels,
    constraintChips: constraintChips,
    constraintProblems: constraintProblems,
    crossoverText: crossoverText,
    downloadLinks: downloadLinks,
    filtersOf: filtersOf,
    fixed: fixed,
    headroom: headroom,
    optimizeBody: optimizeBody,
    seriesOf: seriesOf,
    signedFixed: signedFixed,
    summary: summary,
    totals: totals,
    verificationRows: verificationRows,
    verdict: verdict,
    verdictNumbers: verdictNumbers,
    verifyBody: verifyBody
  };

  global.minirew = Object.assign(global.minirew || {}, { planview: planview });
  if (typeof module !== 'undefined' && module.exports) module.exports = planview;
})(typeof globalThis !== 'undefined' ? globalThis : this);
