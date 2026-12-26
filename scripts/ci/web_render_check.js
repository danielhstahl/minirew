/*
  web_render_check.js - render the console in a DOM and drive it with a real measurement.

  `web_ui_smoke.py` proves the wire contract against a live server; this proves the other
  half of the acceptance wording: the served page actually *renders the profile editor* and
  paints the progress and the results when a measurement arrives.  There is no browser on a
  CI runner, so:

  * `jsdom` gives the document (optional - the check reports SKIP when it is not installed),
  * `fetch` is stubbed from the fixtures the smoke test recorded (`--fixtures DIR`), so what
    gets rendered is a real measurement from the fake rig, not an invented JSON,
  * `EventSource` is a stub that replays the recorded SSE frames in order,
  * `getContext('2d')` is a recording stub, because "the plot was drawn" has to mean
    something when nothing can be rasterised.

  Run it (see scripts/ci/web_check.sh):

      node scripts/ci/web_render_check.js <fixture-dir>

  Exit 0 all checks passed, 1 a check failed, 3 jsdom/fixtures are missing (nothing to check).
*/
'use strict';

const fs = require('node:fs');
const path = require('node:path');

const REPO = path.resolve(__dirname, '..', '..');
const STATIC = path.join(REPO, 'src', 'minirew', 'server', 'static');
const SCRIPTS = ['api.js', 'rigform.js', 'plot.js', 'planview.js', 'session.js', 'ui.js'];
const fixtureDir = process.argv[2] ? path.resolve(process.argv[2]) : null;

function resolveJsdom() {
  const candidates = [];
  if (process.env.JSDOM_PATH) candidates.push(process.env.JSDOM_PATH);
  candidates.push(path.join(REPO, '.ci', 'jsdom', 'node_modules', 'jsdom'));
  candidates.push('jsdom');
  for (const candidate of candidates) {
    try {
      return require(candidate);
    } catch (err) { /* try the next one */ }
  }
  return null;
}

// ------------------------------------------------------------------- reporting

const results = [];
function check(name, ok, detail) {
  results.push({ name: name, ok: !!ok, detail: detail || '' });
  console.log('  ' + (ok ? 'PASS' : 'FAIL') + '  ' + name + (detail ? ' - ' + detail : ''));
  return !!ok;
}
function equal(name, got, want) {
  return check(name, got === want, got === want ? '' : 'got ' + JSON.stringify(got) +
    ', want ' + JSON.stringify(want));
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function until(what, predicate, ms) {
  const deadline = Date.now() + (ms || 5000);
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await sleep(15);
  }
  return check(what, false, 'never happened within the timeout');
}

// ---------------------------------------------------------------- stubs

/** Every `2d` call is counted, so "the curve was drawn" is a number, not a hope. */
function canvasContext(kind) {
  const canvas = this;
  const calls = { stroke: 0, fillText: 0, setTransform: 0, beginPath: 0, kind: kind };
  canvas.__calls = calls;
  const handler = {
    get(target, key) {
      if (key in target) return target[key];
      return function () {
        if (key in calls) calls[key] += 1;
        return undefined;
      };
    },
    set(target, key, value) { target[key] = value; return true; }
  };
  const base = {
    canvas: canvas,
    setTransform: function () { calls.setTransform += 1; },
    clearRect: function () {},
    measureText: function () { return { width: 10 }; }
  };
  return new Proxy(base, handler);
}

function makeFetch(fixtures, posted) {
  const read = (name) => JSON.parse(fs.readFileSync(path.join(fixtures, name), 'utf8'));
  /**
   * The `POST /api/optimize` answer, rebuilt from the stored plan.
   *
   * The smoke records the plan as the server stores it; a re-plan response is that same
   * document plus the request's own summary, which is all the console reads from it.
   */
  const optimizePayload = () => {
    const stored = read('plan.json');
    const meta = stored.meta || {};
    return Object.assign({}, meta, {
      plan_id: stored.plan_id,
      plan: stored.plan,
      artifacts: stored.artifacts,
      constraints: meta.constraints || {},
      totals: stored.totals || {}
    });
  };
  const respond = (payload, status) => {
    const code = status || 200;
    return {
      ok: code === 200,
      status: code,
      url: 'stub',
      text: async () => JSON.stringify(payload)
    };
  };
  return async function fetch(url, options) {
    const target = String(url);
    if (process.env.WEB_RENDER_DEBUG) console.error('fetch', (options && options.method) || 'GET', target);
    const method = ((options && options.method) || 'GET').toUpperCase();
    if (method === 'POST') {
      posted.push({ url: target, body: options && options.body ? JSON.parse(options.body) : {} });
      if (target === '/api/sessions') return respond(read('new-session.json'));
      if (target === '/api/optimize') return respond(optimizePayload());
      const verify = /^\/api\/plans\/[^/]+\/verify$/.exec(target);
      if (verify) {
        const history = read('plan-verification.json');
        return respond(history.latest || (history.verifications || [])[0] || {});
      }
      return respond({});
    }
    if (target === '/api/health') return respond(read('health.json'));
    if (target === '/api/version') return respond(read('version.json'));
    if (target === '/api/devices') return respond(read('devices.json'));
    if (target === '/api/profiles') return respond(read('profiles.json'));
    if (target.startsWith('/api/profiles/')) {
      const name = decodeURIComponent(target.slice('/api/profiles/'.length));
      const file = path.join(fixtures, 'profile-' + name + '.json');
      if (fs.existsSync(file)) return respond(read('profile-' + name + '.json'));
      const all = read('profiles.json');
      const found = (all.profiles || []).find((row) => row.name === name);
      return found
        ? respond({ summary: found, rig: read('profile-smoke-rig.json').rig })
        : respond({ error: { code: 'not_found', message: 'no profile ' + name, status: 404 } }, 404);
    }
    // The box (mini-pep.7). The smoke server has no minidsp-rs daemon behind it, so these are
    // recorded payloads: a Flex HT that reports its master state, refuses to be switched, and
    // has a preset of record with sixteen names on it.
    if (target === '/api/device' || target.startsWith('/api/device?')) {
      return respond(read('device-status.json'));
    }
    if (target === '/api/device/presets') return respond(read('device-presets.json'));
    if (target === '/api/device/labels') return respond(read('device-labels.json'));
    if (method === 'PATCH' && target === '/api/device/master') {
      // The gate is shut in every recorded build, and the refusal is the interesting answer.
      return respond(read('device-refused.json'), 403);
    }
    if (target === '/api/sessions') return respond(read('sessions.json'));
    if (target === '/api/plans') return respond(read('plans.json'));
    if (target === '/api/history' || target.startsWith('/api/history?')) return respond(read('history.json'));
    if (target === '/api/history/stats') return respond(read('history-stats.json'));
    if (target.startsWith('/api/history/diff')) return respond(read('history-diff.json'));
    const stored = /^\/api\/history\/([a-z]+)\/([^/?]+)(?:\?.*)?$/.exec(target);
    if (stored && fs.existsSync(path.join(fixtures, 'history-' + stored[1] + '-' + stored[2] + '.json'))) {
      return respond(read('history-' + stored[1] + '-' + stored[2] + '.json'));
    }
    if (stored && fs.existsSync(path.join(fixtures, 'history-plan.json'))) {
      return respond(read('history-plan.json'));
    }
    if (/^\/api\/plans\/[^/]+\/verification$/.test(target)) return respond(read('plan-verification.json'));
    if (/^\/api\/plans\/[^/]+\/artifacts$/.test(target)) return respond(read('plan-artifacts.json'));
    if (/^\/api\/plans\/[^/]+$/.test(target)) return respond(read('plan.json'));
    const plot = /\/api\/sessions\/[^/]+\/plots\/(.+)$/.exec(target);
    if (plot) {
      const file = path.join(fixtures, 'plots', decodeURIComponent(plot[1]) + '.json');
      if (fs.existsSync(file)) return respond(JSON.parse(fs.readFileSync(file, 'utf8')));
      return respond({ error: { code: 'not_found', message: 'no plot', status: 404 } }, 404);
    }
    if (/^\/api\/sessions\/[^/]+$/.test(target)) return respond(read('session.json'));
    return respond({ error: { code: 'not_found', message: 'stub: ' + method + ' ' + target, status: 404 } }, 404);
  };
}

/** The SSE client, replayed from the recorded frames instead of a socket. */
function installEventSource(window, fixtures) {
  const frames = JSON.parse(fs.readFileSync(path.join(fixtures, 'events.json'), 'utf8'));
  const made = [];
  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.listeners = {};
      this.readyState = 0;
      this.closed = false;
      made.push(this);
      window.__stream = this;
      this.connect();
    }

    addEventListener(type, handler) {
      (this.listeners[type] = this.listeners[type] || []).push(handler);
    }

    connect() {
      this.readyState = 1;
      if (this.onopen) this.onopen();
      // delivered on a later tick, the way a socket would
      setTimeout(() => this.replay(), 0);
    }

    replay() {
      frames.forEach((frame) => {
        (this.listeners[frame.type] || []).forEach((handler) => {
          handler({ data: JSON.stringify(frame.data), lastEventId: String(frame.seq || 0) });
        });
      });
      this.readyState = 2;
      if (this.onerror) this.onerror({});
    }

    close() { this.closed = true; }
  }
  window.EventSource = FakeEventSource;
  window.__streams = made;
  return frames.length;
}

// ---------------------------------------------------------------- the run

async function main() {
  const jsdom = resolveJsdom();
  if (!jsdom) {
    console.log('web_render_check: SKIP (no jsdom - npm install --prefix .ci/jsdom jsdom)');
    return 3;
  }
  if (!fixtureDir || !fs.existsSync(path.join(fixtureDir, 'session.json'))) {
    console.log('web_render_check: SKIP (no fixtures; run web_ui_smoke.py --fixtures DIR)');
    return 3;
  }
  const { JSDOM, VirtualConsole } = typeof jsdom.JSDOM === 'function' ? jsdom
    : { JSDOM: jsdom, VirtualConsole: null };
  console.log('console render check against fixtures ' + fixtureDir);

  const posted = [];
  // jsdom 26 renamed sendTo -> forwardTo; either name is fine, and silence is not.
  let virtualConsole;
  if (VirtualConsole) {
    virtualConsole = new VirtualConsole();
    if (virtualConsole.forwardTo) virtualConsole.forwardTo(console);
    else if (virtualConsole.sendTo) virtualConsole.sendTo(console);
  }
  const dom = new JSDOM(fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8'), {
    url: 'http://127.0.0.1:8033/ui/',
    runScripts: 'outside-only',
    pretendToBeVisual: true,
    virtualConsole: virtualConsole
  });
  const window = dom.window;
  // The operator pastes the token once and the browser remembers it; do the same here,
  // before the scripts run, so the console boots the way a second visit does.
  window.localStorage.setItem('minirew.token', 'fixture-token');
  window.fetch = makeFetch(fixtureDir, posted);
  window.HTMLCanvasElement.prototype.getContext = canvasContext;
  window.URL.createObjectURL = () => 'blob:stub';
  window.confirm = () => true;
  window.prompt = () => 'copied-rig';
  const frameCount = installEventSource(window, fixtureDir);

  SCRIPTS.forEach((name) => {
    window.eval(fs.readFileSync(path.join(STATIC, name), 'utf8'));
  });

  // 1 - the editor hydrates from the profile the server serves -------------------
  await until('the console finished booting', () => window.minirew && window.minirew.ui);
  const doc = window.document;
  const select = doc.getElementById('profile-select');
  await until('the profile list arrived', () => select.options.length > 0);
  check('the profile dropdown is populated', select.options.length > 0,
    select.options.length + ' profiles');
  // wait for boot's own load to settle before driving the select, or the two race
  await until('the first profile finished loading', () => window.minirew.ui.state.profileName);

  select.value = 'smoke-rig';
  select.dispatchEvent(new window.Event('change', { bubbles: true }));
  await until('the editor filled in',
    () => doc.querySelector('[data-key="name"]').value === 'smoke-rig');
  equal('the editor renders all seven Flex HT outputs',
    doc.querySelectorAll('#channel-rows tr').length, 7);
  const firstRow = doc.querySelector('#channel-rows tr');
  equal('the first output is L on output 1',
    firstRow.querySelector('[data-field="name"]').value + '/' +
      firstRow.querySelector('[data-field="output"]').value, 'L/1');
  equal('with the sub on the sub row',
    doc.querySelectorAll('#channel-rows tr')[5].querySelector('[data-field="kind"]').value, 'sub');
  equal('the mic positions are listed',
    doc.querySelectorAll('#position-rows tr').length, 1);
  equal('and the rig name is in the name field',
    doc.querySelector('[data-key="name"]').value, 'smoke-rig');
  equal('the sample rate survived parsing',
    doc.querySelector('[data-key="samplerate"]').value, '48000');
  equal('the measure panel lists one row per output',
    doc.querySelectorAll('#speaker-rows tr').length, 7);
  equal('the smoothing options came from the server',
    doc.querySelectorAll('#smoothing-chips input').length > 3, true);

  // 2 - saving the edited profile posts the whole rig ---------------------------
  doc.querySelector('[data-key="name"]').value = 'smoke-rig';
  posted.length = 0;
  doc.getElementById('btn-save-profile').click();
  await until('saving posted a profile', () => posted.some((p) => p.url === '/api/profiles'));
  const saved = posted.find((p) => p.url === '/api/profiles');
  check('save posts the rig document', !!saved && saved.body.rig.channels.length === 7,
    saved ? saved.body.channels ? 'rows' : 'channels' : 'nothing posted');
  check('including the sweep parameters',
    !!saved && saved.body.rig.channels.every((c) => c.sweep && c.sweep.fend > c.sweep.fstart));

  // 3 - "measure all" drives a session over the stream --------------------------
  posted.length = 0;
  doc.querySelector('.tab[data-tab="measure"]').click();
  equal('the measure panel is shown',
    doc.getElementById('panel-measure').classList.contains('hidden'), false);
  doc.getElementById('btn-measure-all').click();
  await until('measure-all posted a session', () => posted.some((p) => p.url === '/api/sessions'));
  const start = posted.find((p) => p.url === '/api/sessions');
  equal('measure-all asks for the profile', start.body.profile, 'smoke-rig');
  check('and does not name channels (that means "all")',
    start.body.channels === undefined, JSON.stringify(start.body));
  await until('the SSE stream opened', () => window.__streams.length > 0);
  equal('with the token in the query, as EventSource must',
    /access_token=/.test(window.__streams[0].url), true);
  await until('the live table filled from the stream',
    () => doc.querySelectorAll('#live-rows tr').length === 7);
  equal('one live row per sweep', doc.querySelectorAll('#live-rows tr').length, 7);
  equal('every frame was replayed into the event log',
    doc.querySelectorAll('#event-log li').length, frameCount);
  const verdicts = Array.from(doc.querySelectorAll('#live-rows .verdict'))
    .map((node) => node.textContent);
  check('each live row carries a QC verdict',
    verdicts.length === 7 && verdicts.every((v) => v && v !== 'pending'), verdicts.join(','));
  equal('the progress bar finished at 100%',
    doc.getElementById('live-progress').value, 100);

  // 4 - the completed measurements are listed with their plots ------------------
  await until('the results rendered', () => doc.querySelectorAll('#result-cards .card').length === 7);
  equal('one card per measurement', doc.querySelectorAll('#result-cards .card').length, 7);
  const canvases = Array.from(doc.querySelectorAll('#result-cards canvas'));
  equal('each card drew both inline plots', canvases.length, 14);
  check('the plot code actually ran (strokes on both canvases)',
    canvases.every((canvas) => canvas.__calls && canvas.__calls.stroke > 0),
    canvases.map((canvas) => (canvas.__calls || {}).stroke).join(','));
  const redo = doc.querySelectorAll('#result-cards [data-redo]');
  check('each card can be redone on its own', redo.length >= 7, redo.length + ' redo buttons');

  // 5 - the keyboard does the same thing a button does -------------------------
  posted.length = 0;
  doc.getElementById('tab-rig').click();
  doc.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'a', bubbles: true }));
  await until('the a key measures all', () => posted.some((p) => p.url === '/api/sessions'));
  check('a keyboard shortcut started the same session', true);
  posted.length = 0;
  const input = doc.querySelector('[data-key="name"]');
  input.focus();
  input.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'a', bubbles: true }));
  await sleep(40);
  check('typing a letter in a field does not start a run',
    posted.filter((p) => p.url === '/api/sessions').length === 0);

  // 6 - the optimise panel: constraints, plan cards, downloads, verification ----
  const planJson = fs.existsSync(path.join(fixtureDir, 'plan.json'))
    ? JSON.parse(fs.readFileSync(path.join(fixtureDir, 'plan.json'), 'utf8')) : null;
  if (!planJson) {
    console.log('  SKIP  the optimise panel (no plan.json fixture; run web_ui_smoke.py --fixtures)');
  } else {
    doc.querySelector('.tab[data-tab="plan"]').click();
    equal('the optimise panel is shown',
      doc.getElementById('panel-plan').classList.contains('hidden'), false);
    const planOption = doc.querySelector('#plan-select option:checked');
    check('a stored plan is offered with its verification state',
      /verified|no verification/.test((planOption || {}).textContent || ''),
      (planOption || {}).textContent);
    await until('the stored plan opened its cards',
      () => doc.querySelectorAll('#plan-cards .card').length > 0);
    const planCards = doc.querySelectorAll('#plan-cards .card');
    equal('one card per planned channel', planCards.length, (planJson.plan.channels || []).length);
    equal('each card lists its chosen filters, cut and boost',
      doc.querySelectorAll('#plan-cards .filter-table').length, planCards.length);
    check('the filter rows say which kind each one is',
      doc.querySelectorAll('#plan-cards .filter-cut, #plan-cards .filter-boost').length > 0);
    const stats = Array.from(doc.querySelectorAll('#plan-summary .stat')).map((n) => n.textContent);
    check('the summary states the cost: cut, boost and headroom used',
      stats.some((t) => /boost/.test(t)) && stats.some((t) => /headroom/.test(t)) &&
        stats.some((t) => /worst/.test(t)), stats.join(' | ').slice(0, 160));
    const constraintChips = Array.from(doc.querySelectorAll('#plan-constraints .stat'))
      .map((n) => n.textContent);
    check('the constraints that ran are echoed on the screen',
      constraintChips.some((t) => /filters\/output/.test(t)) &&
        constraintChips.some((t) => /cut-only/.test(t)) &&
        constraintChips.some((t) => /band/.test(t)), constraintChips.join(' | ').slice(0, 160));
    check('the plan warnings are shown, not swallowed',
      doc.querySelectorAll('#plan-warnings li').length === (planJson.plan.warnings || []).length,
      doc.querySelectorAll('#plan-warnings li').length + ' of ' +
        (planJson.plan.warnings || []).length);
    const planCanvases = Array.from(doc.querySelectorAll('#plan-cards canvas'));
    equal('each plan card drew its curve plot', planCanvases.length, planCards.length);
    check('the plot code ran on every one (grid + curves stroked)',
      planCanvases.every((canvas) => canvas.__calls && canvas.__calls.stroke > 3),
      planCanvases.map((canvas) => (canvas.__calls || {}).stroke).join(','));
    const downloads = Array.from(doc.querySelectorAll('#plan-downloads button[data-download]'));
    const plannedRew = (planJson.artifacts || []).filter((row) =>
      String(row.kind || '').indexOf('rew:') === 0).length;
    check('the artefact row offers plan, the reports, the preset and one REW text per channel',
      downloads.length >= 4 + plannedRew, downloads.length + ' buttons, ' + plannedRew + ' REW');
    check('the Flex HT preset is one of them',
      downloads.some((b) => /Flex HT/.test(b.textContent)));
    check('each download saves under its content-addressed name',
      downloads.every((b) => /-[0-9a-f]{12}\.[a-z]+$/.test(b.getAttribute('data-name') || '')),
      downloads.map((b) => b.getAttribute('data-name')).join(', ').slice(0, 160));

    // 7 - the verification: measured vs predicted, and what the room actually did
    posted.length = 0;
    doc.getElementById('verify-session').value = 'after-the-preset';
    doc.getElementById('btn-verify-session').click();
    await until('compare posted a verify', () => posted.some((p) => /\/verify$/.test(p.url)));
    const verify = posted.find((p) => /\/verify$/.test(p.url));
    equal('the compare names the session it read', verify.body.session_id, 'after-the-preset');
    await until('the verification table rendered',
      () => doc.querySelectorAll('#verify-cards tbody tr').length > 0);
    const history = JSON.parse(
      fs.readFileSync(path.join(fixtureDir, 'plan-verification.json'), 'utf8'));
    equal('one row per verified channel',
      doc.querySelectorAll('#verify-cards tbody tr').length, (history.latest.rows || []).length);
    check('the plan cards now carry the verdict badge',
      doc.querySelectorAll('#plan-cards .card .verdict').length > 0,
      Array.from(doc.querySelectorAll('#plan-cards .card .verdict'))
        .map((n) => n.textContent).join(','));
    check('the verify summary names the verdict',
      /as-planned|better|worse|no-fit|unverified/.test(doc.getElementById('verify-summary').textContent),
      doc.getElementById('verify-summary').textContent.trim().slice(0, 120));
    check('the cards say what was measured, predicted and delivered',
      /predicted/.test(doc.getElementById('plan-cards').textContent));

    // 8 - the optimise button posts the constraints on screen -------------------
    posted.length = 0;
    doc.getElementById('btn-optimize').click();
    await until('run optimiser posted a plan', () => posted.some((p) => p.url === '/api/optimize'));
    const optimize = posted.find((p) => p.url === '/api/optimize');
    check('run optimiser posts a session and the constraint fields',
      !!optimize.body.session_id && typeof optimize.body.cut_only === 'boolean' &&
        'with_multisub' in optimize.body, JSON.stringify(optimize.body).slice(0, 160));
    await until('the re-plan redrew the cards',
      () => doc.querySelectorAll('#plan-cards .card').length === planCards.length);
    check('the re-plan kept the panel honest (same channels, redrawn)',
      doc.querySelectorAll('#plan-cards .card').length === planCards.length);

    // 9 - Shift+5 reaches the panel from anywhere -------------------------------
    doc.getElementById('tab-rig').click();
    doc.dispatchEvent(new window.KeyboardEvent('keydown',
      { key: '5', shiftKey: true, bubbles: true }));
    equal('Shift+5 reaches the optimise panel',
      doc.getElementById('panel-plan').classList.contains('hidden'), false);
  }

  // 10 - the history panel: the store's listing, a note, a diff ------------------
  const historyJson = fs.existsSync(path.join(fixtureDir, 'history.json'))
    ? JSON.parse(fs.readFileSync(path.join(fixtureDir, 'history.json'), 'utf8')) : null;
  if (!historyJson) {
    console.log('  SKIP  the history panel (no history.json fixture; run web_ui_smoke.py --fixtures)');
  } else {
    doc.querySelector('.tab[data-tab="history"]').click();
    equal('the history panel is shown',
      doc.getElementById('panel-history').classList.contains('hidden'), false);
    await until('the store listed itself',
      () => doc.querySelectorAll('#history-rows tr').length > 0);
    const rows = Array.from(doc.querySelectorAll('#history-rows tr'));
    equal('one row per stored artefact', rows.length, (historyJson.entries || []).length);
    const kinds = Array.from(doc.querySelectorAll('#history-rows tr td:first-child'))
      .map((cell) => cell.textContent.trim());
    check('every row says what kind of thing it is',
      kinds.length > 0 && kinds.every((kind) => kind.length > 0), kinds.join(','));
    const firstRow = rows[0].textContent;
    check('a row carries the date, the size and the inputs hash it is found by',
      /\d{4}-\d{2}-\d{2}/.test(firstRow) && /[\d.]+\s*[kMG]?B/.test(firstRow),
      firstRow.slice(0, 120));
    const noted = (historyJson.entries || []).filter((row) => row.notes);
    check('a note the operator wrote is on the row',
      noted.length === 0 || rows.some((row) => row.textContent.includes(noted[0].notes)),
      noted.length + ' noted entries');

    // --- the box (mini-pep.7): what the device says, and the write that is refused
    await until('the box panel said what is attached',
      () => /hw_id 31/.test(doc.getElementById('device-identity').textContent));
    check('it says writes are switched off',
      /WRITES_ENABLED/.test(doc.getElementById('device-identity').textContent));
    check('the slot list is the box\'s own',
      doc.querySelectorAll('#device-preset option').length === 3,
      doc.querySelectorAll('#device-preset option').length + ' slots');
    check('the active slot is the one selected',
      doc.getElementById('device-preset').value === '1',
      doc.getElementById('device-preset').value);
    equal('a box with no source table gets an empty source select',
      doc.querySelectorAll('#device-source option').length, 0);
    check('and the select is disabled, with upstream\'s reason beside it',
      doc.getElementById('device-source').disabled === true &&
        /no source table/.test(doc.getElementById('device-source-note').textContent),
      doc.getElementById('device-source-note').textContent.slice(0, 60));
    equal('the stored preset\'s labels render one row per port',
      doc.querySelectorAll('#device-labels input').length, 16);
    doc.getElementById('device-gain').value = '-20';
    doc.getElementById('btn-device-gain').click();
    await until('a refused write shows the server\'s sentence, not a bare failure',
      () => /switched off/.test(doc.getElementById('device-note').textContent));
    check('and what would have been sent',
      /gain -- -20/.test(doc.getElementById('device-note').textContent),
      doc.getElementById('device-note').textContent.slice(0, 90));
    check('the chip still names the box',
      /dB/.test(doc.getElementById('device-chip').textContent),
      doc.getElementById('device-chip').textContent);

    // open a row: its detail block appears (the JSON the server chose for that kind)
    const open = doc.querySelector('#history-rows button.tiny');
    check('each row can be opened', !!open);
    if (open) {
      open.click();
      await until('the opened entry rendered its detail',
        () => doc.querySelector('#history-detail pre.dump'));
      check('the detail block is a readable dump, not "[object Object]"',
        (doc.querySelector('#history-detail pre.dump') || {}).textContent
          ? JSON.parse(doc.querySelector('#history-detail pre.dump').textContent) && true : false,
        ((doc.querySelector('#history-detail pre.dump') || {}).textContent || '')
          .trim().replace(/\s+/g, ' ').slice(0, 60));
      check('picking a row names it (path, inputs, kind)',
        (doc.getElementById('history-note').textContent || '').length > 10,
        (doc.getElementById('history-note').textContent || '').slice(0, 90));
    }

    // the compare dropdowns are paired: two sessions, never a session and a plan
    const left = doc.querySelectorAll('#history-left option').length;
    const right = doc.querySelectorAll('#history-right option').length;
    check('the compare dropdowns offer the pairs the server can diff',
      left > 1 && right > 1, (left - 1) + ' x ' + (right - 1));
    const diffFixture = fs.existsSync(path.join(fixtureDir, 'history-diff.json'))
      ? JSON.parse(fs.readFileSync(path.join(fixtureDir, 'history-diff.json'), 'utf8')) : null;
    if (diffFixture) {
      doc.getElementById('history-left').value = diffFixture.left;
      doc.getElementById('history-right').value = diffFixture.right;
      doc.getElementById('btn-history-diff').click();
      await until('the comparison rendered',
        () => doc.querySelectorAll('#history-diff .grid-table tr').length > 1);
      const diffRows = doc.querySelectorAll('#history-diff tbody tr');
      equal('the diff has one row per job the two runs share',
        diffRows.length, (diffFixture.rows || []).length);
      const cells = Array.from((diffRows[0] || { querySelectorAll: () => [] }).querySelectorAll('td'))
        .map((cell) => cell.textContent.trim());
      check('each row shows level, arrival and response deltas with a verdict',
        cells.length >= 5 && /same|drift|changed|missing/.test(cells.join(' ')),
        cells.join(' | ').slice(0, 150));
      check('the chip names the overall verdict',
        /same|drift|changed|missing/.test(doc.getElementById('history-diff-chip').textContent),
        doc.getElementById('history-diff-chip').textContent);
    }

    // retention: the two numbers are the policy, and the dry run is the default button
    check('the retention fields carry the documented defaults',
      doc.getElementById('history-keep-last').value === '10',
      doc.getElementById('history-keep-last').value);
    check('the first prune button says it is a dry run',
      /dry run/.test(doc.getElementById('btn-history-prune').textContent));
  }

  const failed = results.filter((row) => !row.ok);
  console.log('\nweb_render_check: ' + (failed.length ? 'FAILED' : 'OK') +
    ' (' + (results.length - failed.length) + '/' + results.length + ' checks)');
  return failed.length ? 1 : 0;
}

main().then((code) => process.exit(code)).catch((error) => {
  console.log('web_render_check: ERROR ' + (error && error.stack || error));
  process.exit(1);
});
