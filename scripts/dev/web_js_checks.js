// web_js_checks.js - run the console's pure JavaScript and print what it computed.
//
// The front end has no build step and no test runner, but its logic is still logic: a rig
// document that comes back from the form with a field lost, or a live reducer that counts a
// job twice, is a wrong measurement on the screen.  So the pure halves of the scripts
// (`rigform.js`, `session.js`, `plot.js`, the formatters in `api.js`) export themselves for
// node, and this script drives them and prints the result as JSON.
//
// `tests/test_web_js.py` asserts on that JSON, which keeps the expectations in the same
// language as the rest of the suite.  Nothing here needs a browser: no DOM, no fetch, no
// EventSource.
//
//   node scripts/dev/web_js_checks.js            a JSON report on stdout
//   node scripts/dev/web_js_checks.js --pretty   indented, for reading by eye

const path = require("node:path");

const STATIC = path.resolve(__dirname, "../../src/minirew/server/static");
const rigform = require(path.join(STATIC, "rigform.js"));
const live = require(path.join(STATIC, "session.js"));
const plot = require(path.join(STATIC, "plot.js"));
const api = require(path.join(STATIC, "api.js"));
const planview = require(path.join(STATIC, "planview.js"));

/**
 * A plan document in the shape `plan.json` (and so `GET /api/plans/{id}.plan`) has.
 *
 * Two channels, one with a cut and a boost (so the headroom maths has something to say),
 * one with no filters at all (so "nothing to fit" is a rendered case, not a crash), and
 * short curves - the decimated ones the plan publishes, not the full-resolution ones.
 */
function planDocument() {
  const freqs = [100, 200, 400, 800, 1600, 3200];
  return {
    schema: 'minirew-optimizer-plan/1',
    session: { run_id: 'room-1', delay_position: 'mlp', smoothing: '1/6' },
    target: { name: 'config:harman', smoothing: '1/6' },
    limits: { max_total_gain_db: 18, max_filters_per_output: 10, cut_only: true },
    totals: { channels: 2, filters: 3, total_cut_db: -8.02, total_boost_db: 2.5, worst_rms_after_db: 3.9 },
    warnings: ['the sub pair shares one PEQ'],
    channels: [
      {
        channel: 'L', output: 1, 'class': 'satellite', group: 'mains', gain_db: 2.5,
        delay_ms: 12.0,
        peq: [
          { freq_hz: 272.85, q: 1.887, gain_db: -5.02, type: 'PK', purpose: 'cut' },
          { freq_hz: 1764.86, q: 10.0, gain_db: 2.5, type: 'PK', purpose: 'dip' },
          { freq_hz: 3725.92, q: 10.0, gain_db: -3.0, type: 'PK', purpose: 'cut' }
        ],
        crossover: { cutoff_hz: 100, family: 'LR', order: 4 },
        target: { band_hz: [100, 20000], smoothing: '1/6' },
        metrics: { band_hz: [100, 8000], n_filters: 3, rms_before_db: 4.32, rms_after_db: 3.9 },
        spl: { measured_spl_db: 72.6, target_spl_db: 75.0 },
        curves: {
          freqs: freqs, measured_db: [1, 2, 3, 4, 3, 2], target_db: [0, 0, 0, 0, 0, 0],
          eq_db: [-1, -2, -3, -4, -3, -2], corrected_db: [0, 0, 0, 0, 0, 0]
        },
        warnings: ['null rule: 1 dip discounted'],
        notes: ['the next filter did not pay for itself']
      },
      {
        channel: 'SubFront', output: 6, 'class': 'sub', group: 'subs', gain_db: 2.0,
        delay_ms: 11.9, peq: [], crossover: { cutoff_hz: 80, family: 'LR', order: 4 },
        target: { band_hz: [20, 200] }, metrics: { rms_before_db: 1.2, rms_after_db: 1.2 },
        spl: {}, curves: { freqs: freqs, measured_db: [0, 0, 0, 0, 0, 0], target_db: [0, 0, 0, 0, 0, 0] },
        warnings: [], notes: []
      }
    ]
  };
}

/** The artefact rows `GET /api/plans/{id}` sends, trimmed to what the download row reads. */
function artefactRows(withXml) {
  const rows = [
    { kind: 'plan', name: 'plan.json', download_name: 'plan-aaaa.json', url: '/api/plans/p/files/plan.json?sha=aaaa', size_bytes: 40000, digest: 'aaaa' },
    { kind: 'report', name: 'report.md', download_name: 'report-bbbb.md', url: '/x', size_bytes: 9000, digest: 'bbbb' },
    { kind: 'html', name: 'report.html', download_name: 'report-cccc.html', url: '/x', size_bytes: 120000, digest: 'cccc' },
    { kind: 'rew:L', name: 'L.rew.txt', download_name: 'L.rew-dddd.txt', url: '/x', size_bytes: 300, digest: 'dddd' },
    { kind: 'plot:L', name: 'L.svg', download_name: 'L-eeee.svg', url: '/x', size_bytes: 40000, digest: 'eeee' },
    { kind: 'meta', name: 'meta.json', download_name: 'meta-ffff.json', url: '/x', size_bytes: 900, digest: 'ffff' }
  ];
  if (withXml) {
    rows.push({ kind: 'xml', name: 'flex-ht-settings.xml', download_name: 'flex-ht-settings-gggg.xml', url: '/x', size_bytes: 90000, digest: 'gggg' });
  }
  return rows;
}

/** One verification record, as `POST /api/plans/{id}/verify` writes it. */
function verificationRecord() {
  const freqs = [100, 200, 400];
  return {
    verify_id: 'verify-1', session_id: 'room-2', smoothing: '1/6', position: 'mlp',
    tolerance_db: 2, summary: { channels: 2, verdict: 'as-planned', counts: { 'as-planned': 2 } },
    rows: [
      {
        channel: 'L', verdict: 'as-planned', n_filters: 3, qc_verdict: 'ok',
        rms_measured_db: 4.32, rms_predicted_db: 3.9, rms_measured_post_eq_db: 4.0,
        delta_db: 0.1, delivered_db: 0.32,
        curves: {
          planned: { freqs: freqs, measured_db: [1, 2, 3], target_db: [0, 0, 0], corrected_db: [0, 0, 0] },
          post_eq: { freqs: freqs, measured_db: [0.2, 0.1, 0.3], target_db: [0, 0, 0] }
        }
      },
      {
        channel: 'SubFront', verdict: 'no-fit', n_filters: 0, qc_verdict: 'ok',
        rms_measured_db: 1.2, rms_predicted_db: null, rms_measured_post_eq_db: 1.1,
        delta_db: null, delivered_db: 0.1, curves: {}
      }
    ]
  };
}

/** A rig document in the shape the server's own `Rig.to_json_dict()` produces. */
function referenceDocument() {
  return {
    name: 'ht52',
    samplerate: 48000,
    blocksize: 256,
    output_device: 'Flex HT',
    input_device: 'UMIK-2',
    input_channels: 1,
    mic_capsule: 'left',
    spl_weighting: 'c',
    spl_time_weight: 'slow',
    smoothing: ['1/12', '1/6', '1/3'],
    alignment: 'self',
    calibration_file: 'umik.txt',
    min_snr_db: 20,
    max_clip_retries: 2,
    clip_retry_step_db: 6,
    noise_floor_s: 0.5,
    ir_length_s: 0.4,
    positions: [
      { name: 'mlp', xyz_m: [0, 0, 1.1], note: 'main listening position' },
      { name: 'left', xyz_m: [-0.6, 0, 1.1], note: '' }
    ],
    channels: [
      {
        name: 'L', output: 1, kind: 'satellite', group: 'mains', spl_target_db: 75,
        enabled: true, notes: '',
        sweep: { fstart: 100, fend: 20000, duration_s: 6, level_dbfs: -20 },
        position_m: [-1.5, 2.6, 0.9]
      },
      {
        name: 'SubFront', output: 6, kind: 'sub', group: 'subs', spl_target_db: 78,
        enabled: true, notes: '',
        sweep: { fstart: 10, fend: 150, duration_s: 8, level_dbfs: -20 },
        position_m: [-2.2, 3.0, 0.0]
      }
    ],
    notes: ''
  };
}

/**
 * Walk a fake SSE transcript through the reducer the way the browser would.
 *
 * It includes the awkward ones: a duplicate replayed after a reconnect, a job that
 * arrives without a preceding session_started, and a truncation notice.
 */
function replay() {
  const events = [
    { type: 'session_queued', data: { session_id: 'run-1' } },
    {
      type: 'session_started',
      data: { jobs: ['L@mlp', 'SubFront@mlp'], jobs_total: 2, kinds: ['ir'], backend: 'fake' }
    },
    { type: 'job_started', data: { job: 'L@mlp' } },
    {
      type: 'job_done',
      data: {
        job: 'L@mlp', spl: 75.1,
        qc: { job: 'L@mlp', verdict: 'ok', spl_db: 75.1, target_db: 75, error_db: 0.1,
              peak_dbfs: -18.2, snr_db: 55.0, status: 'done' }
      }
    },
    { type: 'progress', data: { jobs_done: 1, jobs_total: 2, percent: 50 } },
    // a reconnect replays the last frame: the counters must not move twice
    {
      type: 'job_done',
      data: {
        job: 'L@mlp', spl: 75.1,
        qc: { job: 'L@mlp', verdict: 'ok', spl_db: 75.1, target_db: 75, error_db: 0.1,
              peak_dbfs: -18.2, snr_db: 55.0, status: 'done' }
      }
    },
    { type: 'job_failed', data: { job: 'SubFront@mlp', error: 'CaptureError: muted output',
      qc: { job: 'SubFront@mlp', verdict: 'failed', note: 'read the error', status: 'failed' } } },
    {
      type: 'session_completed_with_errors',
      data: { status: 'completed_with_errors', counts: { done: 1, failed: 1 } }
    }
  ];
  let state = live.initial({ session_id: 'run-1', status: 'queued' });
  const effects = [];
  events.forEach(function (event) {
    const step = live.reduce(state, event);
    state = step.state;
    effects.push(step.effect);
  });
  return {
    status: state.status,
    terminal: state.terminal,
    percent: state.percent,
    order: state.order,
    logLength: state.log.length,
    effects: effects,
    counts: live.counts(state),
    rows: live.rows(state).map(function (row) {
      return { job: row.job, verdict: row.verdict, peak: row.peak, note: row.note };
    })
  };
}

/** A state rebuilt from a session resource (what a page refresh shows). */
function rebuilt() {
  const state = live.initial({
    session_id: 'run-2', status: 'completed', percent: 100, jobs_total: 2, jobs_done: 2,
    jobs: [{ id: 'L@mlp', status: 'done' }, { id: 'R@mlp', status: 'done' }],
    qc: [
      { job: 'L@mlp', status: 'done', verdict: 'clipped', peak_dbfs: -0.3, note: 'replay quieter' },
      { job: 'R@mlp', status: 'done', verdict: 'ok', peak_dbfs: -18.0 }
    ]
  });
  return { order: state.order, verdicts: live.rows(state).map(function (r) { return r.verdict; }) };
}

/** The optimiser panel's arithmetic, as one JSON blob for the Python assertions. */
function planChecks() {
  const doc = planDocument();
  const rows = planview.channels(doc);
  const verified = planview.verificationRows(verificationRecord());
  const form = {
    session_id: 'room-1', max_filters: '', cut_only: false, min_frequency_hz: '300',
    max_frequency_hz: '', smoothing: '1/6', position: '', target: '', template: '',
    template_xml: '', with_multisub: true, plots: false, channels: ['L']
  };
  return {
    summary: planview.summary(doc).map(function (chip) { return [chip.label, chip.value]; }),
    totals: planview.totals(doc),
    derived: planview.totals({ channels: doc.channels }),
    headroom: planview.headroom(doc),
    headroomNoCap: planview.headroom({ channels: doc.channels }),
    channels: rows.map(function (row) {
      return [row.channel, row.output, row.n_filters, row.cut_db, row.boost_db,
        row.crossover, row.delay_ms, row.rms_before_db, row.rms_after_db];
    }),
    filters: rows[0].filters.map(function (f) { return [f.index, f.kind, f.label, f.purpose]; }),
    emptyFilterRow: planview.filtersOf({ peq: [] }),
    constraints: planview.constraintChips({
      max_filters_per_output: 6, cut_only: false, min_frequency_hz: 300, max_frequency_hz: 3000,
      max_total_gain_db: 18, gain_step_db: 0.5, with_multisub: true
    }).map(function (chip) { return [chip.label, chip.value]; }),
    links: planview.downloadLinks(artefactRows(true)).map(function (l) { return [l.kind, l.label, l.name]; }),
    linksWithoutXml: planview.downloadLinks(artefactRows(false)).map(function (l) { return l.kind; }),
    artefactGroups: (function () {
      const grouped = planview.artefacts(artefactRows(true));
      return [!!grouped.plan, !!grouped.xml, grouped.rew.length, grouped.plots.length,
        grouped.other.map(function (r) { return r.kind; })];
    })(),
    series: planview.seriesOf(rows[0], null).map(function (s) { return [s.name, s.db.length]; }),
    seriesVerified: planview.seriesOf(rows[0], verified.byChannel.L)
      .map(function (s) { return [s.name, s.db.length]; }),
    seriesNoCurves: planview.seriesOf(rows[1], verified.byChannel.SubFront),
    optimizeBody: planview.optimizeBody(form),
    verifyBody: planview.verifyBody({ session_id: 'room-2', tolerance_db: '1.5', channels: [] }),
    verifyBodyBlank: planview.verifyBody({ session_id: '' }),
    problems: planview.constraintProblems({ session_id: '', min_frequency_hz: '4000', max_frequency_hz: '100', max_filters: 99 }),
    problemsClean: planview.constraintProblems({ session_id: 'room-1', max_filters: 5 }),
    verdicts: ['as-planned', 'better', 'worse', 'no-fit', 'made-up'].map(function (v) {
      return [v, planview.verdict(v).kind];
    }),
    verificationRows: verified.list.map(function (r) { return [r.channel, r.verdict]; }),
    verificationSummary: verified.summary,
    verdictNumbers: planview.verdictNumbers(verified.byChannel.L)
  };
}

function report() {
  const rig = referenceDocument();
  const channels = rigform.channelRows(rig);
  const positions = rigform.positionRows(rig);
  const roundTrip = rigform.applyForm(rig, {
    values: { name: 'my-rig', samplerate: '48000', min_snr_db: '24', smoothing: ['1/6'] },
    channels: channels,
    positions: positions
  });
  // and back once more, to be sure the second pass is a fixed point
  const again = rigform.applyForm(roundTrip, {
    values: { name: 'my-rig' },
    channels: rigform.channelRows(roundTrip),
    positions: rigform.positionRows(roundTrip)
  });
  const broken = rigform.applyForm(rig, {
    values: { name: '' },
    channels: [
      { name: 'L', output: '1', kind: 'satellite', group: 'mains', spl_target_db: '75',
        enabled: true, fstart: '100', fend: '40000', duration_s: '6', level_dbfs: '-20',
        x: '', y: '', z: '', notes: '' },
      { name: 'L', output: '1', kind: 'sub', group: 'subs', spl_target_db: '78',
        enabled: true, fstart: '10', fend: '150', duration_s: '8', level_dbfs: '-20',
        x: '', y: '', z: '', notes: '' }
    ],
    positions: []
  });
  return {
    kindSweeps: rigform.KIND_SWEEPS,
    channelRows: channels,
    positionRows: positions,
    roundTrip: {
      name: roundTrip.name,
      min_snr_db: roundTrip.min_snr_db,
      smoothing: roundTrip.smoothing,
      alignmentPreserved: roundTrip.alignment,
      calibrationPreserved: roundTrip.calibration_file,
      channels: roundTrip.channels.length,
      subSweep: roundTrip.channels[1].sweep,
      stable: JSON.stringify(again.channels) === JSON.stringify(roundTrip.channels) &&
        JSON.stringify(again.positions) === JSON.stringify(roundTrip.positions)
    },
    problems: rigform.problems(roundTrip),
    brokenProblems: rigform.problems(broken),
    describe: rigform.describe(rig),
    enabled: rigform.enabledChannels(rig),
    blank: rigform.blankRig('new-rig').channels.map(function (c) { return [c.name, c.output]; }),
    emptyChannel: rigform.emptyChannel(3),
    sessionBodies: {
      all: rigform.sessionBody('ht52', { positions: ['mlp'], kinds: ['ir'], channels: [] }),
      one: rigform.sessionBody('ht52', { positions: ['mlp'], channels: ['L'], kinds: ['ir'] }),
      retry: rigform.sessionBody('ht52', {
        positions: ['mlp'], channels: ['L'], kinds: ['ir'], level_dbfs: '-26', run_id: 'redo-1'
      }),
      blankLevel: rigform.sessionBody('ht52', { positions: [], kinds: [], level_dbfs: '' })
    },
    replay: replay(),
    rebuilt: rebuilt(),
    plot: {
      ticks: plot.logTicks(20, 20000),
      labels: plot.logTicks(20, 20000).map(plot.tickLabel),
      bounds: plot.dbBounds([3, -34]),
      boundsFlat: plot.dbBounds([0, 0]),
      xEnds: [
        plot.xForLog(20, 20, 20000, 600),
        plot.xForLog(1000, 20, 20000, 600),
        plot.xForLog(20000, 20, 20000, 600)
      ].map(function (v) { return Math.round(v * 100) / 100; }),
      xClamped: plot.xForLog(1, 20, 20000, 600),
      yTopBottom: [
        plot.yForDb(12, -24, 12, 200),
        plot.yForDb(-24, -24, 12, 200)
      ].map(function (v) { return Math.round(v * 100) / 100; }),
      msStep: plot.niceStep(200),
      xMs: Math.round(plot.xForMs(100, 200, 600) * 100) / 100
    },
    format: {
      num: [api.num(75.126, 1), api.num(null), api.num(undefined), api.num('x')],      signed: [api.signed(2.5, 1), api.signed(-2.5, 1), api.signed(null)],
      hz: [api.hz(20), api.hz(999), api.hz(1234), api.hz(20000)],
      bytes: [api.bytes(512), api.bytes(2048), api.bytes(3145728), api.bytes(0)],
      plural: [api.plural(1, 'sweep'), api.plural(3, 'sweep')],
      describe: api.describe(new api.ApiError('nope', 404, 'not_found'))
    },
    plan: planChecks(),
    tokenStore: (function () {
      api.setToken('abc');
      const stored = api.token();
      api.setToken('');
      return { stored: stored, cleared: api.token() };
    })()
  };
}

const output = report();
process.stdout.write(JSON.stringify(output, null, process.argv.indexOf('--pretty') >= 0 ? 2 : 0) + '\n');
