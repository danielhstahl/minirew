/*
  ui.js - the wiring: this file only moves data between the API, the reducers and the DOM.

  The rules it keeps to, because they are what makes the console usable at a listening
  seat with one thumb:

  * every action is a button as well as a key, and a key never fires while typing;
  * nothing blocks: a run is SSE, so the page stays live while sweeps play;
  * the server is the only memory - a refresh rebuilds the whole screen from
    `GET /api/sessions/{id}`, which is also what the "runs on this server" list is for;
  * an error is shown as the API's own sentence, never a stack trace or a silent spinner.
*/
(function (global) {
  'use strict';

  const R = global.minirew;
  const api = R.api;
  const rigform = R.rigform;
  const live = R.live;
  const plot = R.plot;
  const planview = R.planview;

  const FLEX_OUTPUTS = 8;
  const PANELS = ['rig', 'measure', 'live', 'results', 'plan', 'history'];
  const HEALTH_POLL_MS = 5000;
  /** What the target dropdown offers when the server did not say (the CLI's two presets). */
  const TARGET_CHOICES = ['', 'flat', 'harman'];

  const state = {
    version: null,
    health: null,
    devices: [],
    profiles: [],
    profileName: null,
    rig: null,
    checked: {},
    positions: {},
    kinds: ['ir'],
    session: null,
    live: null,
    stream: null,
    timer: null,
    startedAt: null,
    results: null,
    smoothing: null,
    selected: null,
    lastAction: null,
    panel: 'rig',
    /** the optimise panel: the open plan, its artefacts, the stored list, the last verification */
    plans: [],
    view: null,
    verification: null,
    templateXml: null,
    templateName: null,
    verifyAfter: null,
    onFinish: null,
    planSession: null,
    /** the history panel: the listing, the picked row, what the compare dropdowns pair */
    history: { entries: [], picked: null, dataDir: '', loaded: false },
    historyPicked: 'session',
    /** the box: whatever the daemon last said, plus the labels that came with it (mini-pep.7) */
    device: { loaded: false, status: null }
  };

  // ------------------------------------------------------------------ tiny DOM

  function $(selector, root) { return (root || document).querySelector(selector); }
  function $$(selector, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(selector));
  }
  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      if (key === 'class') node.className = attrs[key];
      else if (key === 'text') node.textContent = attrs[key];
      else if (key === 'html') node.innerHTML = attrs[key];
      else node.setAttribute(key, attrs[key]);
    });
    (children || []).forEach(function (child) {
      if (child === null || child === undefined) return;
      node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
    });
    return node;
  }
  function clear(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
    return node;
  }
  function on(selector, event, handler) {
    const node = typeof selector === 'string' ? $(selector) : selector;
    if (node) node.addEventListener(event, handler);
    return node;
  }
  function value(selector, fallback) {
    const node = typeof selector === 'string' ? $(selector) : selector;
    if (!node) return fallback === undefined ? '' : fallback;
    if (node.type === 'checkbox') return node.checked;
    return node.value === '' ? (fallback === undefined ? '' : fallback) : node.value;
  }
  function setValue(selector, given) {
    const node = typeof selector === 'string' ? $(selector) : selector;
    if (node) node.value = given === null || given === undefined ? '' : given;
  }
  function chip(text, kind) {
    return el('span', { class: 'chip ' + (kind || ''), text: text });
  }
  function toast(message, kind) {
    const box = $('#toast');
    if (!box) return;
    box.appendChild(el('div', { class: kind || '', text: String(message) }));
    const timer = global.setTimeout(function () {
      const node = box.lastChild;
      if (node) box.removeChild(node);
    }, kind === 'bad' ? 7000 : 3500);
    if (kind !== 'bad') global.clearTimeout(timer);
  }
  function fail(error) {
    const text = R.describe(error);
    if (error && error.status === 401) toast('needs the bearer token - paste it at the top', 'bad');
    else toast(text, 'bad');
    if (global.console) global.console.warn(text, error);
  }

  // ---------------------------------------------------------------- the token

  function installToken() {
    R.tokenFromHash();
    const input = $('#token-input');
    setValue(input, R.token());
    $('#token-hint').textContent = R.token() ? 'token remembered' : 'token needed';
    on('#token-form', 'submit', function (event) {
      event.preventDefault();
      R.setToken(value('#token-input', '').trim());
      $('#token-hint').textContent = R.token() ? 'token remembered' : 'no token stored';
      refreshAll();
    });
    R.watchToken(function () { setValue('#token-input', R.token()); });
  }

  // ------------------------------------------------------------------ startup

  async function boot() {
    installToken();
    installTabs();
    installEditorButtons();
    installMeasureButtons();
    installLiveButtons();
    installResultsButtons();
    installPlanButtons();
    installHistoryButtons();
    installDevicePanel();
    installKeyboard();
    installHelp();
    global.setInterval(pollHealth, HEALTH_POLL_MS);
    await pollHealth();
    await refreshAll();
  }

  async function pollHealth() {
    try {
      const health = await api.get('/api/health');
      state.health = health;
      const busy = health.active_session;
      const node = $('#server-chip');
      node.className = 'chip ' + (busy ? 'busy' : 'ok');
      node.textContent = (health.backend || '?') + ' · ' + (busy ? 'busy ' + busy : 'idle') +
        ' · v' + health.version;
      node.title = 'store: ' + (health.root || '?');
    } catch (error) {
      const node = $('#server-chip');
      node.className = 'chip bad';
      node.textContent = 'server unreachable';
    }
  }

  async function refreshAll() {
    if (!R.token() && state.health && state.health.auth) {
      $('#profile-note').textContent = 'paste the bearer token at the top to load the profiles.';
      return;
    }
    try {
      state.version = await api.get('/api/version');
    } catch (error) {
      state.version = null;
      if (error && error.status !== 401) fail(error);
      return;
    }
    fillSelects();
    await loadProfiles();
    loadDevices();
    loadSessions();
    loadPlans();
  }

  function fillSelects() {
    const version = state.version || {};
    fill('#f-output-device', null);
    options('select[data-key="mic_capsule"]', version.mic_capsules || ['left', 'right', 'first', 'mean']);
    options('select[data-key="spl_weighting"]', version.spl_weightings || ['z', 'a', 'c']);
    options('select[data-key="spl_time_weight"]', version.spl_time_weights || ['fast', 'slow']);
    const smoothis = (version.smoothing_options || ['1/12', '1/6', '1/3']).concat(['none']);
    selectValues('#opt-smoothing', smoothis, '1/6');
    selectValues('#opt-target', TARGET_CHOICES, '');
    state.kinds = ['ir'];
    const kinds = version.measurement_kinds || ['level', 'sweep', 'ir'];
    clear($('#kinds-picker .chips'));
    kinds.forEach(function (kind) {
      $('#kinds-picker .chips').appendChild(check(kind, kind, state.kinds.indexOf(kind) >= 0));
    });
  }

  /** Fill a <select> from plain values, keeping whatever the operator had picked. */
  function selectValues(selector, values, preferred) {
    const node = $(selector);
    if (!node) return;
    const had = node.value;
    clear(node);
    values.forEach(function (value) {
      node.appendChild(el('option', { value: value, text: value || 'config' }));
    });
    node.value = had && values.indexOf(had) >= 0 ? had : (preferred || values[0] || '');
    if (values.indexOf(node.value) < 0) node.value = values[0] || '';
  }

  function fill() { /* placeholder kept for symmetry with options() */ }

  function options(selector, values) {
    const node = $(selector);
    if (!node) return;
    clear(node);
    values.forEach(function (value) {
      node.appendChild(el('option', { value: value, text: value }));
    });
  }

  function check(name, label, isChecked) {
    const box = el('input', { type: 'checkbox', value: name });
    if (isChecked) box.checked = true;
    return el('label', {}, [box, ' ' + label]);
  }

  async function loadDevices() {
    try {
      const devices = await api.get('/api/devices');
      state.devices = devices.devices || [];
      const list = clear($('#device-list'));
      state.devices.forEach(function (device) {
        list.appendChild(el('option', { value: device.name }));
      });
    } catch (error) {
      state.devices = [];   // a probe that fails (device busy on a real card) is not news
    }
  }

  // ---------------------------------------------------------------- profiles

  async function loadProfiles(preferred) {
    const payload = await api.get('/api/profiles');
    state.profiles = payload.profiles || [];
    const select = clear($('#profile-select'));
    state.profiles.forEach(function (row) {
      select.appendChild(el('option', {
        value: row.name,
        text: row.name + (row.builtin ? ' (built in)' : '') +
          (row.error ? ' - unreadable' : ' [' + (row.channel_count || 0) + ' out / ' +
            (row.position_count || 0) + ' pos]')
      }));
    });
    const wanted = preferred || state.profileName || payload.default || 'default';
    if (state.profiles.some(function (row) { return row.name === wanted; })) {
      select.value = wanted;
      await selectProfile(wanted);
    }
  }

  async function selectProfile(name) {
    try {
      const payload = await api.get('/api/profiles/' + encodeURIComponent(name));
      state.profileName = name;
      state.rig = payload.rig;
      state.checked = {};
      rigform.enabledChannels(state.rig).forEach(function (n) { state.checked[n] = true; });
      state.positions = {};
      (state.rig.positions || []).forEach(function (p, i) { state.positions[p.name] = i === 0; });
      renderEditor();
      $('#profile-note').textContent = (payload.summary.builtin ? 'built-in reference rig'
        : 'profile "' + name + '"') + ' - editing does not save it until you press save.';
      renderMeasure();
    } catch (error) {
      fail(error);
    }
  }

  /** Read every form control back into a rig document (unknown fields preserved). */
  function readForm() {
    const values = {};
    $$('#profile-editor [data-key]').forEach(function (node) {
      const key = node.getAttribute('data-key');
      if (node.getAttribute('data-type') === 'list') {
        values[key] = $$('input:checked', node).map(function (box) { return box.value; });
        return;
      }
      if (node.tagName === 'SPAN') return;
      values[key] = node.value;
    });
    return rigform.applyForm(state.rig, {
      values: values,
      channels: readRows('#channel-rows', ['name', 'output', 'kind', 'group', 'spl_target_db',
        'fstart', 'fend', 'duration_s', 'level_dbfs', 'x', 'y', 'z', 'notes', 'enabled']),
      positions: readRows('#position-rows', ['name', 'x', 'y', 'z', 'note'])
    });
  }

  function readRows(selector, fields) {
    return $$(selector + ' tr').map(function (row) {
      const out = {};
      fields.forEach(function (field) {
        const node = row.querySelector('[data-field="' + field + '"]');
        if (!node) return;
        out[field] = node.type === 'checkbox' ? node.checked : node.value;
      });
      return out;
    });
  }

  function renderEditor() {
    const rig = state.rig;
    if (!rig) return;
    $$('#profile-editor [data-key]').forEach(function (node) {
      const key = node.getAttribute('data-key');
      if (node.getAttribute('data-type') === 'list') {
        const chosen = (rig[key] || []).map(String);
        clear(node);
        (state.version && state.version.smoothing_options || ['1/1', '1/3', '1/6', '1/12', '1/24'])
          .forEach(function (label) {
            node.appendChild(check(label, label, chosen.indexOf(label) >= 0));
          });
        return;
      }
      if (node.tagName === 'SPAN') return;
      node.value = rig[key] === null || rig[key] === undefined ? '' : rig[key];
    });
    renderChannelRows();
    renderPositionRows();
  }

  function renderChannelRows() {
    const body = clear($('#channel-rows'));
    rigform.channelRows(state.rig).forEach(function (row, index) {
      body.appendChild(channelRow(row, index));
    });
    const rig = readForm();
    const problems = rigform.problems(rig);
    $('#channel-note').textContent = problems.length ? problems[0] : '';
  }

  function cell(node) {
    return el('td', {}, [node]);
  }

  function input(field, value, type, extra) {
    const attrs = { 'data-field': field, type: type || 'text', value: value };
    Object.keys(extra || {}).forEach(function (key) { attrs[key] = extra[key]; });
    return el('input', attrs);
  }

  function channelRow(row, index) {
    const kind = el('select', { 'data-field': 'kind' });
    (state.version && state.version.channel_kinds || ['satellite', 'sub', 'full'])
      .forEach(function (name) {
        const option = el('option', { value: name, text: name });
        if (name === row.kind) option.selected = true;
        kind.appendChild(option);
      });
    const out = el('select', { 'data-field': 'output', title: 'Flex HT output number' });
    for (let n = 1; n <= FLEX_OUTPUTS; n += 1) {
      const option = el('option', { value: String(n), text: String(n) });
      if (n === Number(row.output)) option.selected = true;
      out.appendChild(option);
    }
    const enabled = el('input', { type: 'checkbox', 'data-field': 'enabled' });
    if (row.enabled) enabled.checked = true;
    return el('tr', { 'data-index': String(index) }, [
      cell(enabled),
      cell(input('name', row.name, 'text', { size: 6, spellcheck: 'false' })),
      cell(out),
      cell(kind),
      cell(input('group', row.group, 'text', { size: 6 })),
      cell(input('spl_target_db', row.spl_target_db, 'number', { step: '0.5', size: 4 })),
      cell(input('fstart', row.fstart, 'number', { step: '1', size: 5 })),
      cell(input('fend', row.fend, 'number', { step: '1', size: 6 })),
      cell(input('duration_s', row.duration_s, 'number', { step: '0.5', size: 4 })),
      cell(input('level_dbfs', row.level_dbfs, 'number', { step: '0.5', size: 5 })),
      cell(el('span', { class: 'mono' }, [
        input('x', row.x, 'number', { step: '0.01', size: 4 }), ' ',
        input('y', row.y, 'number', { step: '0.01', size: 4 }), ' ',
        input('z', row.z, 'number', { step: '0.01', size: 4 })
      ])),
      cell(el('button', {
        class: 'tiny', 'data-action': 'drop-channel', title: 'remove this output'
      }, ['x']))
    ]);
  }

  function renderPositionRows() {
    const body = clear($('#position-rows'));
    rigform.positionRows(state.rig).forEach(function (row, index) {
      body.appendChild(el('tr', { 'data-index': String(index) }, [
        cell(input('name', row.name, 'text', { size: 8, spellcheck: 'false' })),
        cell(input('x', row.x, 'number', { step: '0.01', size: 5 })),
        cell(input('y', row.y, 'number', { step: '0.01', size: 5 })),
        cell(input('z', row.z, 'number', { step: '0.01', size: 5 })),
        cell(input('note', row.note, 'text', { size: 18, class: 'wide' })),
        cell(el('button', { class: 'tiny', 'data-action': 'drop-position' }, ['x']))
      ]));
    });
  }

  function installEditorButtons() {
    on('#profile-select', 'change', function (event) { selectProfile(event.target.value); });
    on('#btn-save-profile', 'click', saveProfile);
    on('#btn-new-profile', 'click', function () {
      state.rig = rigform.blankRig('new-rig');
      state.profileName = null;
      renderEditor();
      renderMeasure();
      $('#profile-note').textContent = 'new profile: press save to store it.';
    });
    on('#btn-duplicate-profile', 'click', duplicateProfile);
    on('#btn-delete-profile', 'click', deleteProfile);
    on('#btn-export-profile', 'click', exportProfile);
    on('#import-file', 'change', importProfile);
    on('#btn-add-channel', 'click', function () {
      const rig = readForm();
      rig.channels.push(rigform.emptyChannel(rig.channels.length));
      state.rig = rig;
      renderChannelRows();
      renderMeasure();
    });
    on('#btn-add-position', 'click', function () {
      const rig = readForm();
      rig.positions.push(rigform.emptyPosition(rig.positions.length));
      state.rig = rig;
      renderPositionRows();
      renderMeasure();
    });
    on('#btn-apply-sweeps', 'click', function () {
      $$('#channel-rows tr').forEach(function (row) {
        const kind = row.querySelector('[data-field="kind"]').value;
        const sweep = rigform.kindSweep(kind);
        row.querySelector('[data-field="fstart"]').value = sweep.fstart;
        row.querySelector('[data-field="fend"]').value = sweep.fend;
        row.querySelector('[data-field="duration_s"]').value = sweep.duration_s;
        row.querySelector('[data-field="level_dbfs"]').value = sweep.level_dbfs;
      });
      toast('every row now has its kind\u0027s reference sweep');
    });
    on('#f-all-spl', 'change', function (event) {
      const target = event.target.value;
      if (target === '') return;
      $$('#channel-rows [data-field="spl_target_db"]').forEach(function (node) {
        node.value = target;
      });
    });
    document.addEventListener('click', function (event) {
      const action = event.target.getAttribute && event.target.getAttribute('data-action');
      if (!action) return;
      const row = event.target.closest('tr');
      if (!row) return;
      const rig = readForm();
      if (action === 'drop-channel') {
        rig.channels.splice(Number(row.getAttribute('data-index')), 1);
        state.rig = rig;
        renderChannelRows();
        renderMeasure();
      } else if (action === 'drop-position') {
        rig.positions.splice(Number(row.getAttribute('data-index')), 1);
        state.rig = rig;
        renderPositionRows();
        renderMeasure();
      }
    });
  }

  async function saveProfile() {
    if (!state.rig) return;
    const rig = readForm();
    const problems = rigform.problems(rig);
    if (problems.length) {
      toast('fix this first: ' + problems[0], 'bad');
      return;
    }
    const name = String(rig.name || '').trim();
    try {
      const payload = await api.post('/api/profiles', { name: name, rig: rig });
      state.profileName = payload.name;
      state.rig = payload.rig;
      await loadProfiles(payload.name);
      $('#profile-note').textContent = 'saved as "' + payload.name + '" (' +
        (payload.created ? 'created' : 'replaced') + ').';
      toast('profile ' + payload.name + ' saved', 'ok');
      renderMeasure();
    } catch (error) {
      fail(error);
    }
  }

  async function duplicateProfile() {
    if (!state.rig) return;
    const rig = readForm();
    const name = prompt('name for the copy', (state.profileName || rig.name || 'profile') + '-copy');
    if (!name) return;
    try {
      const payload = await api.post('/api/profiles', { name: name, rig: rig });
      await loadProfiles(payload.name);
      toast('copied to ' + payload.name, 'ok');
    } catch (error) {
      fail(error);
    }
  }

  async function deleteProfile() {
    const name = state.profileName;
    if (!name) return;
    if (!global.confirm('delete profile "' + name + '"?')) return;
    try {
      await api.del('/api/profiles/' + encodeURIComponent(name));
      await loadProfiles('default');
      toast('deleted ' + name);
    } catch (error) {
      fail(error);
    }
  }

  function exportProfile() {
    if (!state.rig) return;
    const rig = readForm();
    const blob = new Blob([JSON.stringify(rig, null, 2)], { type: 'application/json' });
    const link = el('a', {
      href: global.URL.createObjectURL(blob),
      download: (rig.name || 'rig') + '.json'
    });
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  }

  function importProfile(event) {
    const file = event.target.files && event.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = function () {
      try {
        state.rig = JSON.parse(String(reader.result));
        state.profileName = null;
        renderEditor();
        renderMeasure();
        toast('loaded ' + file.name + ' into the editor - press save to store it', 'ok');
      } catch (error) {
        toast('that file is not JSON: ' + error.message, 'bad');
      }
    };
    reader.readAsText(file);
    event.target.value = '';
  }

  // ---------------------------------------------------------------- measuring

  function renderMeasure() {
    const rig = state.rig;
    if (!rig) return;
    $('#measure-summary').textContent = rigform.describe(rig);
    const picker = clear($('#position-picker .chips'));
    (rig.positions || []).forEach(function (position) {
      const box = check(position.name, position.name, state.positions[position.name]);
      box.querySelector('input').addEventListener('change', function (event) {
        state.positions[position.name] = event.target.checked;
      });
      picker.appendChild(box);
    });
    const body = clear($('#speaker-rows'));
    (rig.channels || []).forEach(function (channel, index) {
      const last = state.results && qcFor(state.results, channel.name);
      const enabled = channel.enabled !== false;
      const box = el('input', { type: 'checkbox' });
      box.checked = !!state.checked[channel.name];
      box.addEventListener('change', function (event) {
        state.checked[channel.name] = event.target.checked;
      });
      const button = el('button', {
        class: 'tiny primary', 'data-measure': channel.name, disabled: enabled ? null : 'disabled'
      }, ['measure']);
      body.appendChild(el('tr', { 'data-channel': channel.name }, [
        cell(box),
        cell(el('input', { type: 'checkbox', 'data-enable': channel.name,
          checked: enabled ? 'checked' : null })),
        cell(el('strong', { text: channel.name })),
        cell(el('span', { class: 'mono', text: channel.kind + ' out ' + channel.output })),
        cell(el('span', { class: 'mono', text: String(channel.output) })),
        cell(el('span', { class: 'mono', text: R.num(channel.spl_target_db, 1) + ' dB' })),
        cell(el('span', {}, [last ? verdictBadge(last) : el('span', { class: 'dim', text: 'not measured' })]))
      ]));
    });
  }

  function qcFor(session, channel) {
    const rows = (session && session.qc) || [];
    for (let i = 0; i < rows.length; i += 1) {
      if (rows[i].channel === channel) return rows[i];
    }
    return null;
  }

  function verdictBadge(qc) {
    return el('span', {
      class: 'verdict ' + (qc.verdict || 'pending'),
      title: qc.note || '',
      text: qc.verdict || 'pending'
    });
  }

  function installMeasureButtons() {
    on('#btn-measure-all', 'click', function () {
      measure({ channels: [] }, 'measure all');
    });
    on('#btn-measure-checked', 'click', function () {
      const names = Object.keys(state.checked).filter(function (n) { return state.checked[n]; });
      if (!names.length) { toast('tick at least one output', 'bad'); return; }
      measure({ channels: names }, 'measure ' + names.join(','));
    });
    on('#btn-cancel-session', 'click', cancelSession);
    document.addEventListener('click', function (event) {
      const channel = event.target.getAttribute && event.target.getAttribute('data-measure');
      if (channel) measure({ channels: [channel] }, 'measure ' + channel);
    });
    document.addEventListener('change', function (event) {
      const name = event.target.getAttribute && event.target.getAttribute('data-enable');
      if (!name) return;
      const rig = readForm();
      (rig.channels || []).forEach(function (channel) {
        if (channel.name === name) channel.enabled = event.target.checked;
      });
      state.rig = rig;
      state.checked[name] = event.target.checked;
    });
  }

  function selectedPositions() {
    return Object.keys(state.positions).filter(function (name) { return state.positions[name]; });
  }

  async function measure(overrides, label) {
    const body = rigform.sessionBody(state.profileName, {
      positions: selectedPositions(),
      kinds: state.kinds,
      channels: overrides.channels || [],
      level_dbfs: value('#level-input', ''),
      run_id: value('#run-id-input', '')
    });
    if (overrides.positions) body.positions = overrides.positions;
    if (overrides.level_dbfs !== undefined) body.level_dbfs = overrides.level_dbfs;
    state.lastAction = { label: label, body: body };
    setValue('#run-id-input', '');
    try {
      const record = await api.post('/api/sessions', body);
      startWatching(record);
      toast('started ' + record.session_id + ' (' + record.jobs_total + ' sweeps)', 'ok');
    } catch (error) {
      fail(error);
    }
  }

  async function cancelSession() {
    if (!state.session) return;
    try {
      await api.post('/api/sessions/' + encodeURIComponent(state.session.session_id) + '/cancel', {});
      toast('cancel requested - the current sweep finishes first');
    } catch (error) {
      fail(error);
    }
  }

  // ------------------------------------------------------------------- live

  function startWatching(record) {
    stopStream();
    state.session = record;
    state.live = live.initial(record);
    state.startedAt = Date.now();
    $('#live-title').textContent = record.session_id;
    setRunning(true);
    showPanel('live');
    state.stream = R.openStream(record.session_id, {
      onEvent: onStreamEvent,
      onError: function () { /* EventSource is retrying from the last id */ },
      onClosed: function () { if (state.session) finishSession(); }
    }, state.version && state.version.event_types);
    state.timer = global.setInterval(tickTimer, 1000);
  }

  function onStreamEvent(event) {
    const step = live.reduce(state.live, event);
    state.live = step.state;
    renderLive();
    if (step.effect === 'done') finishSession();
    else if (step.effect === 'refresh') refreshSession();
  }

  function finishSession() {
    stopStream();
    setRunning(false);
    if (state.timer) { global.clearInterval(state.timer); state.timer = null; }
    refreshSession();
    // A verify run is a measurement with a question attached: once the sweeps are in, ask it.
    if (state.onFinish) {
      const done = state.onFinish;
      state.onFinish = null;
      done();
    }
  }

  function stopStream() {
    if (state.stream) state.stream.close();
    state.stream = null;
  }

  function setRunning(running) {
    ['#btn-cancel-session', '#btn-cancel-live'].forEach(function (selector) {
      const node = $(selector);
      if (node) node.disabled = !running;
    });
    const badge = $('#live-badge');
    badge.className = 'badge ' + (running ? 'busy' : '');
    badge.textContent = '';
  }

  function tickTimer() {
    if (!state.startedAt) return;
    const seconds = Math.round((Date.now() - state.startedAt) / 1000);
    $('#live-timer').textContent = seconds + ' s';
  }

  async function refreshSession() {
    if (!state.session) return;
    try {
      const record = await api.get('/api/sessions/' + encodeURIComponent(state.session.session_id));
      state.session = record;
      // Rebuild the live table from the journal so a page that missed events (or was
      // reloaded) shows the truth rather than a half-finished guess. The event log is the
      // operator's transcript of the run, so it survives the rebuild instead of vanishing
      // the moment the terminal event arrives.
      const transcript = state.live ? state.live.log : [];
      state.live = live.initial(record);
      state.live.log = transcript.slice(-live.LOG_LIMIT);
      renderLive();
      state.results = record;
      renderResults(record);
      const badge = $('#live-badge');
      badge.className = 'badge ' + (record.status === 'completed' ? 'ok'
        : (record.status === 'failed' || record.status === 'completed_with_errors' ? 'bad' : ''));
      badge.textContent = ' ' + record.status;
      loadSessions();
    } catch (error) {
      fail(error);
    }
  }

  function renderLive() {
    const view = state.live;
    if (!view) return;
    const rows = live.rows(view);
    $('#live-progress').value = view.percent;
    $('#live-percent').textContent = view.percent + '% (' + view.jobsDone + '/' + view.jobsTotal + ')';
    const body = clear($('#live-rows'));
    rows.forEach(function (row) {
      body.appendChild(el('tr', {}, [
        cell(el('strong', { text: row.job })),
        cell(el('span', { class: 'mono', text: row.status })),
        cell(el('span', { class: 'num', text: R.num(row.spl, 1) })),
        cell(el('span', { class: 'num', text: R.signed(row.errorDb, 1) })),
        cell(el('span', { class: 'num', text: R.num(row.peak, 1) })),
        cell(el('span', { class: 'num', text: R.num(row.snr, 1) })),
        cell(verdictBadge({ verdict: row.verdict, note: row.note })),
        cell(el('span', { class: 'suggest', text: row.note }))
      ]));
    });
    const log = clear($('#event-log'));
    view.log.slice(-80).forEach(function (entry) {
      log.appendChild(el('li', {
        class: live.TERMINAL[entry.type] ? 'terminal' : '',
        text: '#' + entry.seq + ' ' + entry.type + (entry.job ? ' ' + entry.job : '')
      }));
    });
    $('#event-count').textContent = String(view.log.length);
    $('#live-title').textContent = view.id + ' · ' + view.status;
  }

  function installLiveButtons() {
    on('#btn-cancel-live', 'click', cancelSession);
    on('#btn-clear-live', 'click', function () {
      stopStream();
      state.live = null;
      state.session = null;
      state.startedAt = null;
      clear($('#live-rows'));
      clear($('#event-log'));
      $('#live-title').textContent = 'idle';
      $('#live-progress').value = 0;
      $('#live-percent').textContent = '0%';
      setRunning(false);
    });
  }

  // ---------------------------------------------------------------- results

  async function loadSessions() {
    try {
      const payload = await api.get('/api/sessions');
      const list = clear($('#session-list'));
      const sessions = (payload.sessions || []).slice().reverse();
      sessions.slice(0, 25).forEach(function (record) {
        list.appendChild(el('li', {}, [
          el('button', {
            class: 'tiny', 'data-open-session': record.session_id
          }, [record.session_id]),
          el('span', { class: 'dim small', text: record.profile + ' · ' + record.status +
            ' · ' + R.num(record.jobs_done, 0) + '/' + R.num(record.jobs_total, 0) })
        ]));
      });
      document.querySelectorAll('[data-open-session]').forEach(function (node) {
        node.addEventListener('click', function () {
          openSession(node.getAttribute('data-open-session'));
        });
      });
      // The same runs are what the optimiser plans, newest first, and only the ones that
      // finished: a session with no completed sweeps has nothing to fit.
      selectValues('#plan-session-select', sessions.filter(function (record) {
        return record.status === 'completed' || record.status === 'completed_with_errors';
      }).map(function (record) { return record.session_id; }), state.planSession);
      if (payload.active_session) setRunning(true);
    } catch (error) {
      /* the run list is a convenience; a failed poll is not worth a toast */
    }
  }

  async function openSession(id) {
    try {
      const record = await api.get('/api/sessions/' + encodeURIComponent(id));
      state.session = record;
      state.results = record;
      renderResults(record);
      showPanel('results');
    } catch (error) {
      fail(error);
    }
  }

  function renderResults(record) {
    const head = clear($('#results-head'));
    head.appendChild(el('strong', { text: record.session_id }));
    head.appendChild(chip(record.status, record.status === 'completed' ? 'ok' : ''));
    head.appendChild(el('span', {
      class: 'dim',
      text: record.profile + ' · ' + R.plural((record.qc || []).length, 'job') +
        ' · ' + R.num(record.duration_s, 1) + ' s'
    }));
    const cards = clear($('#result-cards'));
    const rows = record.qc || [];
    if (!rows.length) {
      cards.appendChild(el('p', { class: 'note', text: 'nothing measured in this run yet.' }));
      return;
    }
    const select = clear($('#smoothing-select'));
    const smoothis = ['1/12', '1/6', '1/3', 'none'];
    smoothis.forEach(function (label) {
      select.appendChild(el('option', { value: label, text: label }));
    });
    if (state.smoothing) select.value = state.smoothing;
    rows.forEach(function (qc) {
      cards.appendChild(resultCard(record, qc));
    });
    rows.forEach(function (qc) { drawCard(record, qc); });
  }

  function resultCard(record, qc) {
    const mag = el('canvas', { class: 'plot', 'data-plot': 'mag', 'data-job': qc.job });
    const ir = el('canvas', { class: 'plot', 'data-plot': 'ir', 'data-job': qc.job });
    const buttons = [
      el('button', {
        class: 'tiny', 'data-redo': qc.job, title: 'measure this one again'
      }, ['redo'])
    ];
    if (qc.suggested_level_dbfs !== null && qc.suggested_level_dbfs !== undefined) {
      buttons.push(el('button', {
        class: 'tiny', 'data-redo': qc.job, 'data-level': String(qc.suggested_level_dbfs)
      }, ['redo at ' + R.num(qc.suggested_level_dbfs, 1) + ' dBFS']));
    }
    const links = el('div', { class: 'link-row' });
    (qc.artifacts || []).forEach(function (name) {
      // Fetched with the bearer header and saved as a blob: the API takes the token in a
      // query on the SSE stream only, so a bare <href> here would be a 401 in a new tab.
      links.appendChild(el('button', {
        class: 'tiny', 'data-download': '/api/sessions/' + encodeURIComponent(record.session_id) +
          '/artifacts/' + encodeURIComponent(slugOf(qc.job)) + '/' + encodeURIComponent(name)
      }, [name]));
    });
    return el('div', { class: 'card', 'data-job': qc.job }, [
      el('h3', {}, [
        el('span', { text: qc.job }),
        verdictBadge(qc),
        el('span', { class: 'dim small', text: (qc.kind || '') + (qc.group ? ' / ' + qc.group : '') })
      ]),
      el('div', { class: 'qc-strip' }, [
        'SPL ' + R.num(qc.spl_db, 1) + ' dB',
        'target ' + R.num(qc.target_db, 1),
        '\u0394 ' + R.signed(qc.error_db, 1) + ' dB',
        'peak ' + R.num(qc.peak_dbfs, 1) + ' dBFS',
        'SNR ' + R.num(qc.snr_db, 1) + ' dB',
        'arrival ' + R.num(qc.arrival_ms, 2) + ' ms',
        qc.clip_retries ? qc.clip_retries + ' clip retries' : '',
        qc.clipped ? 'CLIPPED' : ''
      ].filter(Boolean).map(function (text) { return el('span', { text: text }); })),
      el('p', { class: 'suggest', text: (qc.note || '') + ((qc.warnings || []).length ?
        '  [' + qc.warnings.join('; ') + ']' : '') }),
      el('div', { class: 'row' }, buttons),
      el('div', { class: 'plot-row' }, [
        el('div', {}, [mag, el('div', { class: 'plot-caption', text: 'magnitude, smoothed' })]),
        el('div', {}, [ir, el('div', { class: 'plot-caption', text: 'impulse response (dB rel. peak)' })])
      ]),
      links
    ]);
  }

  function slugOf(job) {
    // The store slugs "L@mlp" to a directory name; the artefact route wants that name, and
    // the session resource's own artefact list is the authority when the slug is unusual.
    return String(job).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
  }

  async function drawCard(record, qc) {
    const smoothing = state.smoothing && state.smoothing !== 'auto'
      ? '?smoothing=' + encodeURIComponent(state.smoothing) : '';
    try {
      const payload = await api.get('/api/sessions/' + encodeURIComponent(record.session_id) +
        '/plots/' + encodeURIComponent(qc.job) + smoothing);
      const card = document.querySelector('.card[data-job="' + cssEscape(qc.job) + '"]');
      if (!card) return;
      plot.magnitude(card.querySelector('canvas[data-plot="mag"]'), payload.magnitude, {
        caption: payload.channel + ' @ ' + payload.position + '  ' +
          (payload.smoothing ? payload.smoothing + ' oct smoothing' : 'raw') +
          '  ' + R.hz(payload.magnitude.band_hz ? payload.magnitude.band_hz[0] : 20) + '-' +
          R.hz(payload.magnitude.band_hz ? payload.magnitude.band_hz[1] : 20000) + ' Hz'
      });
      plot.impulse(card.querySelector('canvas[data-plot="ir"]'), payload.ir, {
        caption: 'arrival ' + R.num(payload.ir.arrival_ms, 2) + ' ms · ' +
          R.num(payload.ir.length_ms, 0) + ' ms window'
      });
    } catch (error) {
      // No plot for a job that never measured is normal; say so in the card, not with a toast.
      global.console && global.console.info('no plot for ' + qc.job + ': ' + R.describe(error));
    }
  }

  function cssEscape(text) {
    return String(text).replace(/["\\]/g, '\\$&');
  }

  function installResultsButtons() {
    on('#btn-refresh-results', 'click', function () {
      if (state.session) refreshSession();
    });
    on('#smoothing-select', 'change', function (event) {
      state.smoothing = event.target.value;
      if (state.results) renderResults(state.results);
    });
    document.addEventListener('click', function (event) {
      const job = event.target.getAttribute && event.target.getAttribute('data-redo');
      if (!job) return;
      const level = event.target.getAttribute('data-level');
      const parts = job.split('@');
      const overrides = { channels: [parts[0]], positions: [parts[1]] };
      if (level) overrides.level_dbfs = Number(level);
      measure(overrides, 'redo ' + job);
    });
  }

  // ---------------------------------------------------------------- optimise
  /*
   * The optimise panel: constraints in, plan out, artefacts down, verification after.
   *
   * The panel is deliberately stateless about the fit itself - it never recomputes a filter,
   * it posts `POST /api/optimize` and draws what comes back - and everything it shows is
   * re-readable from the server (`GET /api/plans/{id}`), so reloading does not lose a plan.
   * The arithmetic (what a row means) lives in `planview.js`; this is DOM.
   */

  function planForm() {
    const cutOnly = $('#opt-cut-only');
    const multisub = $('#opt-multisub');
    return {
      session_id: value('#plan-session-select', ''),
      max_filters: value('#opt-max-filters', ''),
      cut_only: cutOnly ? cutOnly.checked : true,
      min_frequency_hz: value('#opt-fmin', ''),
      max_frequency_hz: value('#opt-fmax', ''),
      smoothing: value('#opt-smoothing', ''),
      position: value('#opt-position', ''),
      target: value('#opt-target', ''),
      with_multisub: multisub ? multisub.checked : true,
      template: value('#opt-template-path', ''),
      template_xml: state.templateXml || ''
    };
  }

  function setChip(selector, text, kind) {
    const node = $(selector);
    if (!node) return;
    node.className = 'chip ' + (kind || '');
    node.textContent = text || '';
  }

  /**
   * The stored-plan dropdown, labelled with what makes two plans different decisions: how
   * much EQ it chose, and whether anyone has checked it against the room since. A plan with
   * no verification is still a promise, and the download button beside it means something
   * different than it does beside one the room already agreed with.
   */
  function fillPlanSelect(preferred) {
    const node = $('#plan-select');
    if (!node) return;
    const has = function (planId) {
      return state.plans.some(function (row) { return row.plan_id === planId; });
    };
    clear(node);
    state.plans.forEach(function (row) {
      node.appendChild(el('option', {
        value: row.plan_id,
        text: [row.plan_id,
          row.totals ? R.plural(row.totals.filters, 'filter') : '',
          row.verifications ? 'verified ×' + row.verifications : 'no verification'
        ].filter(Boolean).join('  ·  ')
      }));
    });
    node.value = [preferred, node.value].filter(Boolean).filter(has)[0] ||
      (state.plans.length ? state.plans[state.plans.length - 1].plan_id : '');
  }

  async function loadPlans() {
    try {
      const payload = await api.get('/api/plans');
      state.plans = payload.plans || [];
      const wanted = state.view ? state.view.plan_id : null;
      fillPlanSelect(wanted || (state.plans.length ? state.plans[state.plans.length - 1].plan_id : ''));
      if (!state.view && state.plans.length) {
        openPlan($('#plan-select').value);
      }
    } catch (error) {
      /* as with the run list: an empty plan list is not a toast-worthy failure */
    }
  }

  async function runOptimizer() {
    const form = planForm();
    const problems = planview.constraintProblems(form);
    if (problems.length) {
      $('#optimize-note').textContent = problems.join(' ');
      toast(problems[0], 'bad');
      return;
    }
    const body = planview.optimizeBody(form);
    $('#optimize-note').textContent = 'fitting ' + body.session_id + '…';
    setChip('#optimize-chip', 'fitting', 'busy');
    try {
      const payload = await api.post('/api/optimize', body);
      state.planSession = payload.session_id;
      setValue('#verify-session', '');
      $('#optimize-note').textContent = payload.plan_id + ' fitted from ' + payload.session_id +
        ': ' + R.plural(payload.totals.filters, 'filter') + ', ' +
        R.signed(payload.totals.total_cut_db, 2) + ' dB of cut and ' +
        R.signed(payload.totals.total_boost_db, 2) + ' dB of boost.';
      toast('planned ' + payload.plan_id, 'ok');
      showPlan(payload.plan_id, {
        document: payload.plan,
        artifacts: payload.artifacts,
        constraints: payload.constraints,
        meta: payload
      });
      await loadPlans();
    } catch (error) {
      $('#optimize-note').textContent = R.describe(error);
      fail(error);
    } finally {
      setChip('#optimize-chip', '');
    }
  }

  async function openPlan(planId) {
    if (!planId) return;
    try {
      const payload = await api.get('/api/plans/' + encodeURIComponent(planId));
      showPlan(payload.plan_id, {
        document: payload.plan,
        artifacts: payload.artifacts,
        constraints: payload.constraints,
        meta: payload.meta || {}
      });
      state.verification = null;
      if (payload.verification) await loadVerification(planId);
    } catch (error) {
      fail(error);
    }
  }

  /** Make one plan the open one (from either the optimise response or the stored resource). */
  function showPlan(planId, parts) {
    state.view = {
      plan_id: planId,
      document: parts.document,
      artifacts: parts.artifacts || [],
      constraints: parts.constraints || {},
      meta: parts.meta || {}
    };
    if (state.view.meta.session_id) state.planSession = state.view.meta.session_id;
    state.verification = null;
    renderVerification();
  }

  async function loadVerification(planId) {
    try {
      const record = await api.get('/api/plans/' + encodeURIComponent(planId) + '/verification');
      state.verification = record.latest || null;
      renderVerification();
    } catch (error) {
      if (error && error.status !== 404) global.console && global.console.info(R.describe(error));
      renderVerification();
    }
  }

  function renderPlan() {
    const view = state.view;
    const cards = clear($('#plan-cards'));
    if (!view) {
      clear($('#plan-summary'));
      clear($('#plan-constraints'));
      clear($('#plan-downloads'));
      clear($('#plan-warnings'));
      cards.appendChild(el('p', { class: 'note', text: 'no plan open - pick a session and run the optimiser.' }));
      return;
    }
    const document_ = view.document || {};
    chipsInto('#plan-summary', planview.summary(document_));
    chipsInto('#plan-constraints', planview.constraintChips(view.constraints));
    const notes = clear($('#plan-warnings'));
    (document_.warnings || []).forEach(function (text) {
      notes.appendChild(el('li', { class: 'note', text: text }));
    });
    const session = document_.session || {};
    $('#plan-id-chip').textContent = view.plan_id + ' · from ' + (session.run_id || 'a session') +
      (session.delay_position ? ' · seat ' + session.delay_position : '');
    renderDownloads();
    const verified = state.verification
      ? planview.verificationRows(state.verification).byChannel : {};
    const rows = planview.channels(document_);
    rows.forEach(function (row) { cards.appendChild(planCard(row, verified[row.channel])); });
    rows.forEach(function (row) { drawPlanCard(row, verified[row.channel]); });
  }

  function chipsInto(selector, chips) {
    const box = clear($(selector));
    (chips || []).forEach(function (item) {
      box.appendChild(el('span', { class: 'stat ' + (item.kind || '') }, [
        el('span', { class: 'dim', text: item.label + ' ' }),
        el('strong', { text: item.value })
      ]));
    });
  }

  function renderDownloads() {
    const box = clear($('#plan-downloads'));
    const links = planview.downloadLinks((state.view || {}).artifacts || []);
    if (!links.length) {
      box.appendChild(el('span', { class: 'note', text: 'nothing written yet.' }));
      return;
    }
    links.forEach(function (link) {
      box.appendChild(el('button', {
        class: 'tiny download',
        'data-download': link.row.url,
        'data-name': link.row.download_name,
        title: link.row.download_name + ' · ' + R.bytes(link.row.size_bytes) +
          ' · sha256 ' + link.row.digest
      }, [link.label + ' ↓']));
    });
  }

  function planCard(row, verifiedRow) {
    const canvas = el('canvas', { class: 'plot', 'data-plan-plot': row.channel });
    const strip = [
      'trim ' + R.signed(row.gain_db, 1) + ' dB',
      'delay ' + R.num(row.delay_ms, 2) + ' ms',
      'RMS ' + R.num(row.rms_before_db, 2) + ' → ' + R.num(row.rms_after_db, 2) + ' dB',
      row.filters.length ? R.signed(row.cut_db, 2) + ' dB cut' : '',
      row.filters.length ? R.signed(row.boost_db, 2) + ' dB boost' : '',
      row.band_hz && row.band_hz.length === 2
        ? 'band ' + R.hz(row.band_hz[0]) + '-' + R.hz(row.band_hz[1]) + ' Hz' : '',
      row.spl && row.spl.measured_spl_db !== undefined
        ? 'SPL ' + R.num(row.spl.measured_spl_db, 1) + '/' + R.num(row.spl.target_spl_db, 1) + ' dB'
        : ''
    ].filter(Boolean).map(function (text) { return el('span', { text: text }); });
    return el('div', { class: 'card', 'data-plan-channel': row.channel }, [
      el('h3', {}, [
        el('span', { text: row.channel }),
        el('span', { class: 'chip', text: 'out ' + row.output }),
        verifiedRow
          ? verdictBadge({ verdict: verifiedRow.verdict, note: planview.verdict(verifiedRow.verdict).text })
          : null,
        el('span', {
          class: 'dim small',
          text: (row['class'] || '') + (row.group ? ' / ' + row.group : '') +
            (row.crossover ? ' · ' + row.crossover : '')
        })
      ]),
      el('div', { class: 'qc-strip' }, strip),
      filterTable(row),
      el('div', { class: 'plot-row full' }, [el('div', {}, [
        canvas,
        el('div', {
          class: 'plot-caption',
          text: verifiedRow
            ? 'measured, target, predicted - and what the room did after the preset'
            : 'measured, target, predicted post-EQ'
        })
      ])]),
      verifiedRow
        ? el('p', {
          class: 'suggest',
          text: planview.verdict(verifiedRow.verdict).text + ' · ' +
            planview.verdictNumbers(verifiedRow).join(' · ')
        })
        : null,
      (row.warnings.length || row.notes.length)
        ? el('details', {}, [
          el('summary', { text: (row.warnings.length ? row.warnings.length + ' warning(s), ' : '') + row.notes.length + ' note(s)' }),
          notesList(row)
        ])
        : null
    ]);
  }

  function notesList(row) {
    const list = el('ul', { class: 'plain-list' });
    row.warnings.concat(row.notes).forEach(function (text) {
      list.appendChild(el('li', { text: String(text) }));
    });
    return list;
  }

  function filterTable(row) {
    const body = el('tbody');
    if (!row.filters.length) {
      body.appendChild(el('tr', {}, [el('td', {
        colspan: '5', class: 'dim',
        text: 'no filters - this channel was already inside the tolerance, or nothing paid for itself'
      })]));
    }
    row.filters.forEach(function (filter) {
      body.appendChild(el('tr', { class: 'filter-' + filter.kind }, [
        el('td', { class: 'num', text: String(filter.index) }),
        el('td', { class: 'num', text: R.num(filter.freq_hz, 2) }),
        el('td', { class: 'num ' + filter.kind, text: R.signed(filter.gain_db, 2) }),
        el('td', { class: 'num', text: R.num(filter.q, 2) }),
        el('td', {}, [
          chip(filter.kind, filter.kind === 'boost' ? 'warn' : 'ok'),
          el('span', { class: 'dim small', text: ' ' + (filter.purpose || filter.type) })
        ])
      ]));
    });
    return el('table', { class: 'grid-table filter-table' }, [
      el('thead', {}, [el('tr', {},
        ['#', 'Hz', 'dB', 'Q', 'cut or boost'].map(function (text) { return el('th', { text: text }); }))]),
      body
    ]);
  }

  function drawPlanCard(row, verifiedRow) {
    const card = document.querySelector('.card[data-plan-channel="' + cssEscape(row.channel) + '"]');
    if (!card) return;
    plot.curves(card.querySelector('canvas[data-plan-plot]'),
      planview.seriesOf(row, verifiedRow), {
        band_hz: row.band_hz,
        caption: row.channel + ' · ' + (row.n_filters
          ? R.plural(row.n_filters, 'filter') : 'no filters')
      });
  }

  async function runVerify(sessionId, options) {
    const view = state.view;
    if (!view) { toast('open or run a plan first', 'bad'); return; }
    if (!sessionId) { toast('name the session measured after the preset, or press verify now', 'bad'); return; }
    setChip('#verify-chip', 'comparing', 'busy');
    try {
      const record = await api.post('/api/plans/' + encodeURIComponent(view.plan_id) + '/verify',
        planview.verifyBody({
          session_id: sessionId, tolerance_db: value('#verify-tolerance', '')
        }));
      state.verification = record;
      setValue('#verify-session', sessionId);
      if (options && options.show) showPanel('plan');
      renderVerification();
      toast(record.summary.verdict + ' — ' + R.plural(record.summary.channels, 'channel') +
        ' compared against ' + sessionId, record.summary.verdict_kind === 'bad' ? 'bad' : 'ok');
      loadPlans();
    } catch (error) {
      fail(error);
    } finally {
      setChip('#verify-chip', '');
    }
  }

  /**
   * The verify flow the ticket asks for: measure the plan's channels again (same seat, same
   * profile), and compare as soon as the run ends.  The user watches the live panel while the
   * sweeps play; the comparison is wired to fire on the terminal event.
   */
  async function measureThenVerify() {
    const view = state.view;
    if (!view) { toast('open or run a plan first', 'bad'); return; }
    const source = (view.meta || {}).session_id || state.planSession;
    if (!source) {
      toast('this plan does not say which session it came from - name one to compare', 'bad');
      return;
    }
    let origin;
    try {
      origin = await api.get('/api/sessions/' + encodeURIComponent(source));
    } catch (error) {
      fail(error);
      return;
    }
    const channels = planview.channels(view.document || {}).map(function (row) { return row.channel; });
    const seat = ((view.document || {}).session || {}).delay_position ||
      (origin.positions || [])[0] || '';
    const body = { profile: origin.profile, kinds: ['ir'] };
    if (channels.length) body.channels = channels;
    if (seat) body.positions = [seat];
    state.onFinish = function () { runVerify(origin.session_id, { show: true }); };
    try {
      const record = await api.post('/api/sessions', body);
      state.onFinish = function () { runVerify(record.session_id, { show: true }); };
      startWatching(record);
      toast('measuring ' + R.plural(record.jobs_total, 'sweep') + ' to verify the plan', 'ok');
    } catch (error) {
      state.onFinish = null;
      fail(error);
    }
  }

  function renderVerification() {
    renderPlan();
    const head = clear($('#verify-summary'));
    const cards = clear($('#verify-cards'));
    const record = state.verification;
    if (!record) {
      head.appendChild(el('span', {
        text: 'not verified yet - flash the preset, measure the same seats again, then compare.'
      }));
      return;
    }
    const summary = record.summary || {};
    head.appendChild(verdictBadge({
      verdict: summary.verdict, note: planview.verdict(summary.verdict).text
    }));
    head.appendChild(el('span', {
      class: 'dim small',
      text: ' ' + record.verify_id + ' · session ' + record.session_id + ' · ' +
        (record.smoothing || '') + (record.position ? ' · seat ' + record.position : '') +
        ' · tolerance ±' + R.num(record.tolerance_db, 1) + ' dB' +
        (summary.worst_delta_db === null ? '' : ' · worst ' + R.signed(summary.worst_delta_db, 2) + ' dB')
    }));
    const rows = planview.verificationRows(record).list;
    const body = el('tbody');
    rows.forEach(function (row) {
      body.appendChild(el('tr', {}, [
        el('td', { text: row.channel }),
        el('td', { class: 'num', text: R.num(row.rms_measured_db, 2) }),
        el('td', { class: 'num', text: R.num(row.rms_predicted_db, 2) }),
        el('td', { class: 'num', text: R.num(row.rms_measured_post_eq_db, 2) }),
        el('td', { class: 'num', text: R.signed(row.delta_db, 2) }),
        el('td', { class: 'num', text: R.signed(row.delivered_db, 2) }),
        el('td', {}, [verdictBadge({ verdict: row.verdict, note: planview.verdict(row.verdict).text })]),
        el('td', {
          class: 'dim small',
          text: (row.qc_verdict ? row.qc_verdict : '-') + ' · ' + R.plural(row.n_filters, 'filter')
        })
      ]));
    });
    cards.appendChild(el('div', { class: 'scroller' }, [
      el('table', { class: 'grid-table' }, [
        el('thead', {}, [el('tr', {}, [
          'channel', 'measured', 'predicted', 'measured post-EQ', 'Δ vs plan', 'delivered',
          'verdict', 'the re-measurement'
        ].map(function (text) { return el('th', { text: text }); }))]),
        body
      ])
    ]));
    (record.notes || []).forEach(function (text) {
      cards.appendChild(el('p', { class: 'note', text: text }));
    });
  }

  function installPlanButtons() {
    on('#btn-optimize', 'click', runOptimizer);
    on('#btn-plan-refresh', 'click', function () {
      if (state.view) openPlan(state.view.plan_id);
    });
    on('#plan-select', 'change', function (event) { openPlan(event.target.value); });
    on('#plan-session-select', 'change', function (event) { state.planSession = event.target.value; });
    on('#btn-verify-measure', 'click', measureThenVerify);
    on('#btn-verify-session', 'click', function () {
      runVerify(value('#verify-session', '').trim());
    });
    on('#opt-template-file', 'change', function (event) {
      const file = event.target.files && event.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = function () {
        state.templateXml = String(reader.result || '');
        state.templateName = file.name;
        setValue('#opt-template-path', '');
        $('#optimize-note').textContent = 'preset export ' + file.name + ' (' +
          R.bytes(file.size) + ') will be sent with the request.';
      };
      reader.onerror = function () { toast('could not read ' + file.name, 'bad'); };
      reader.readAsText(file);
    });
    // One delegated handler for every artefact button (results cards and the plan panel).
    document.addEventListener('click', function (event) {
      const path = event.target.getAttribute && event.target.getAttribute('data-download');
      if (!path) return;
      const name = event.target.getAttribute('data-name') || '';
      api.download(path, name ? { filename: name } : {}).then(function (saved) {
        toast('saved ' + saved.name + (saved.bytes ? ' (' + R.bytes(saved.bytes) + ')' : ''), 'ok');
      }).catch(fail);
    });
  }

  // ------------------------------------------------------------------ history
  //
  // The store's own panel: what is on disk, what was said about it, and what changed
  // between two of them. It is deliberately dumb: every action is one documented call, and
  // the tables are rendered from the payloads the server already shapes
  // (`/api/history`, `/api/history/diff`, `/api/history/prune`), so a row here is a row the
  // CLI prints too.

  // ----------------------------------------------------- the box: live controls (mini-pep.7)
  //
  //  Every control here is one call to one endpoint on `minirew.server.device`, and the server is
  //  the only place a decision is made: which slots the box reports, which inputs it can be
  //  switched between, whether a write is allowed at all.  The panel says back what the server
  //  said - including "refused", which with ADR 0004 Decision 5's gate shut is the honest answer
  //  to three of the four writes, and which is shown in full (with the command that names what
  //  would have gone over the wire) instead of being flattened into a generic failure.
  //
  //  Nothing is read on page load: a status read is a daemon call, so it waits for the tab, like
  //  the store listing beside it.

  function installDevicePanel() {
    on('#btn-device-refresh', 'click', function () { loadDevice(); });
    on('#btn-device-gain', 'click', function () {
      const gain = value('#device-gain', '');
      if (gain === '') { toast('a gain in dB first', 'bad'); return; }
      deviceAsk('patch', '/api/device/master', { gain_db: Number(gain) }, 'gain ' + gain + ' dB');
    });
    on('#btn-device-mute', 'click', function () {
      deviceAsk('patch', '/api/device/master', { mute: true }, 'mute');
    });
    on('#btn-device-unmute', 'click', function () {
      deviceAsk('patch', '/api/device/master', { mute: false }, 'unmute');
    });
    on('#btn-device-preset-recall', 'click', function () {
      const slot = value('#device-preset', '');
      if (slot === '') { toast('pick a slot first', 'bad'); return; }
      deviceAsk('patch', '/api/device/presets', { active: Number(slot) }, 'recall slot ' + slot);
    });
    on('#btn-device-preset-name', 'click', function () {
      const slot = value('#device-preset', '');
      if (slot === '') { toast('pick a slot first', 'bad'); return; }
      const names = {};
      names[slot] = value('#device-preset-name', '');
      deviceAsk('patch', '/api/device/presets', { names: names }, 'slot ' + slot + ' named');
    });
    on('#btn-device-source', 'click', function () {
      const source = value('#device-source', '');
      if (!source) { toast('pick a source first', 'bad'); return; }
      deviceAsk('patch', '/api/device/sources', { source: source }, 'source ' + source);
    });
  }

  /** One device write, and the two possible endings: it went, or it was refused and said why. */
  async function deviceAsk(method, path, body, label) {
    try {
      const payload = await api[method](path, body);
      setChip('#device-chip', label + ' sent', 'ok');
      $('#device-note').textContent = payload.note || '';
      await loadDevice();
      return payload;
    } catch (error) {
      if (error && error.code === 'device_write_gated') {
        const commands = (error.details && error.details.cli_commands) || [];
        setChip('#device-chip', 'refused: ' + label, 'bad');
        $('#device-note').textContent = R.describe(error) +
          (commands.length ? '  \u00b7  would send: ' + commands.join(' ; ') : '');
        return null;
      }
      fail(error);
      return null;
    }
  }

  async function loadDevice() {
    setChip('#device-chip', 'asking the daemon...', '');
    let status;
    try {
      status = await api.get('/api/device');
    } catch (error) {
      setChip('#device-chip', 'the server did not answer', 'bad');
      fail(error);
      return;
    }
    state.device.status = status;
    if (!status.reachable) {
      setChip('#device-chip', 'no daemon', 'bad');
      $('#device-note').textContent = status.error || 'the minidsp-rs daemon is not answering';
      clear($('#device-identity'));
      return;
    }
    // The slots and the labels are separate calls because they are separate questions: the
    // first needs the box, the second only the store. Either may fail on its own, and the
    // panel says which one did rather than going blank.
    let slots = null;
    try { slots = await api.get('/api/device/presets'); } catch (error) { slots = null; }
    let labels = null;
    try {
      labels = await api.get('/api/device/labels');
    } catch (error) {
      labels = { problem: R.describe(error) };
    }
    renderDevice(status, slots, labels);
  }

  function renderDevice(status, slots, labels) {
    const dev = status.device || {};
    const master = status.master || {};
    const sources = status.sources || {};
    const identity = dev.identity || {};
    setChip(
      '#device-chip',
      (dev.product_name || 'a device') + ' \u00b7 ' +
      (master.gain_db === null || master.gain_db === undefined
        ? 'gain unreadable' : master.gain_db + ' dB') +
      (master.mute ? ' \u00b7 muted' : ''),
      master.mute ? 'busy' : 'ok'
    );
    $('#device-note').textContent = (status.notes || []).join(' ');
    const card = el('div', { class: 'card' }, [
      el('h4', {
        text: (dev.product_name || 'a device') + ' \u00b7 slot ' + master.preset +
          ' \u00b7 ' + (master.source || 'no source')
      }),
      el('p', {
        class: 'note',
        text: 'hw_id ' + identity.hw_id + ' / dsp_version ' + identity.dsp_version +
          (identity.serial === undefined ? '' : ' \u00b7 serial ' + identity.serial) +
          ' \u00b7 ' + (dev.verdict || '?')
      }),
      el('p', {
        class: 'note',
        text: status.writes_enabled
          ? 'this server has device writes enabled'
          : 'writes are refused: WRITES_ENABLED is off, ADR 0004 Decision 5'
      })
    ]);
    (dev.notes || []).forEach(function (line) {
      card.appendChild(el('p', { class: 'note', text: line }));
    });
    clear($('#device-identity')).appendChild(card);
    if (master.gain_db !== null && master.gain_db !== undefined) {
      setValue('#device-gain', master.gain_db);
    }
    const rows = (slots && slots.slots) || [];
    const named = {};
    rows.forEach(function (row) { named[String(row.slot)] = row.name || ''; });
    selectValues('#device-preset', rows.map(function (row) { return String(row.slot); }),
      String(master.preset));
    $('#device-preset').disabled = !rows.length;
    $('#device-preset-name').value = named[String(master.preset)] || '';
    $('#device-preset-name').placeholder = 'name slot ' + master.preset + ' (minirew only)';
    const changeable = sources.changeable && (sources.selectable || []).length > 0;
    selectValues('#device-source', sources.selectable || [], sources.active);
    $('#device-source').disabled = !changeable;
    $('#btn-device-source').disabled = !changeable;
    $('#device-source-note').textContent = changeable
      ? 'live: ' + sources.active
      : (sources.reason || '');
    renderDeviceLabels(labels);
  }

  /**
   * The preset's port names, renamed into a new **version** of the stored preset.
   *
   * No daemon and no gate: a Flex HT's labels live in the XML file the desktop app exports, and
   * renaming one is a store write (`minirew.history.PresetStore.set_labels`), so the six gains and
   * delays the box cannot report stay labelled as the file's numbers rather than implied live.
   */
  function renderDeviceLabels(labels) {
    const host = clear($('#device-labels'));
    if (!labels) return;
    if (labels.problem) {
      host.appendChild(el('p', { class: 'note', text: labels.problem }));
      return;
    }
    const rows = [['output', labels.output || {}], ['input', labels.input || {}]];
    const body = el('tbody');
    rows.forEach(function (pair) {
      Object.keys(pair[1]).sort(function (a, b) { return Number(a) - Number(b); })
        .forEach(function (port) {
          body.appendChild(el('tr', {}, [
            el('td', { text: pair[0] + ' ' + port }),
            el('td', { text: pair[1][port] || '(unnamed)' }),
            el('td', {}, [el('input', {
              type: 'text', spellcheck: 'false', 'data-kind': pair[0], 'data-port': port,
              value: pair[1][port] || ''
            })])
          ]));
        });
    });
    const table = el('table', { class: 'grid-table' }, [
      el('thead', {}, [el('tr', {}, [
        el('th', { text: 'port' }), el('th', { text: 'as stored' }), el('th', { text: 'rename to' })
      ])])
    ]);
    table.appendChild(body);
    host.appendChild(el('div', { class: 'card' }, [
      el('h4', { text: 'labels \u00b7 ' + labels.preset + ' v' + labels.version }),
      table,
      el('div', { class: 'row wrap' }, [
        el('button', { id: 'btn-device-labels-save', text: 'save as a new version' }),
        el('span', {
          class: 'note',
          text: 'a rename writes the store, never the box: the daemon has no label field'
        })
      ])
    ]));
    on('#btn-device-labels-save', 'click', function () {
      const changed = { output: {}, input: {} };
      $$('#device-labels input').forEach(function (node) {
        const kind = node.getAttribute('data-kind');
        const port = node.getAttribute('data-port');
        if (node.value !== (labels[kind][port] || '')) changed[kind][port] = node.value;
      });
      if (!Object.keys(changed.output).length && !Object.keys(changed.input).length) {
        toast('nothing renamed', 'bad');
        return;
      }
      deviceAsk('patch', '/api/device/labels',
        Object.assign({ preset: labels.preset }, changed), 'labels');
    });
  }

  function historyQuery() {
    const query = {};
    const kind = value('#history-kind', '');
    const since = value('#history-since', '');
    const search = value('#history-search', '');
    if (kind) query.kind = kind;
    if (since) query.since = since;
    if (search) query.search = search;
    return query;
  }

  function historyPath(entry) {
    return '/api/history/' + encodeURIComponent(entry.kind) + '/' + encodeURIComponent(entry.id);
  }

  async function loadHistory() {
    const chip = $('#history-chip');
    chip.className = 'chip';
    chip.textContent = 'reading the store...';
    try {
      const query = historyQuery();
      const path = '/api/history' + (Object.keys(query).length
        ? '?' + Object.keys(query).map(function (key) {
          return key + '=' + encodeURIComponent(query[key]);
        }).join('&') : '');
      const payload = await api.get(path);
      state.history.entries = payload.entries || [];
      state.history.dataDir = payload.data_dir || '';
      renderHistory();
      chip.className = 'chip ok';
      chip.textContent = R.plural(state.history.entries.length, 'entry') +
        ' in ' + (state.history.dataDir || 'the store');
    } catch (error) {
      chip.className = 'chip bad';
      chip.textContent = 'the store did not answer';
      fail(error);
    }
  }

  function renderHistory() {
    const rows = $('#history-rows');
    clear(rows);
    const picks = { session: [], plan: [] };
    state.history.entries.forEach(function (entry) {
      if (entry.kind === 'session' || entry.kind === 'plan') {
        picks[entry.kind].push(entry);
      }
      rows.appendChild(historyRow(entry));
    });
    if (!state.history.entries.length) {
      rows.appendChild(el('tr', {}, [el('td', { colspan: '8', class: 'note' },
        ['nothing stored yet'])]));
    }
    // The compare dropdowns follow the list: diff a session against a session, a plan
    // against a plan, and never offer a pairing the server would refuse.
    const wanted = state.history.entries.length && picks[state.historyPicked]
      ? state.historyPicked : (picks.session.length ? 'session' : 'plan');
    state.historyPicked = wanted;
    fillCompare('#history-left', picks[wanted] || []);
    fillCompare('#history-right', picks[wanted] || []);
  }

  function fillCompare(selector, entries) {
    const select = $(selector);
    if (!select) return;
    const before = select.value;
    clear(select);
    select.appendChild(el('option', { value: '' }, ['(choose one)']));
    entries.forEach(function (entry) {
      select.appendChild(el('option', { value: entry.id }, [
        entry.id + ' \u00b7 ' + (entry.created_at || '').slice(0, 16)
      ]));
    });
    select.value = before && entries.some(function (e) { return e.id === before; }) ? before : '';
  }

  function historyRow(entry) {
    const picked = state.history.picked &&
      state.history.picked.kind === entry.kind && state.history.picked.id === entry.id;
    // Handlers are attached, not stringified into an attribute: `el` writes attributes.
    const open = el('button', { class: 'tiny', title: 'read this entry (its note, its files, its detail)' }, ['open']);
    on(open, 'click', function () { pickHistory(entry); });
    const drop = el('button', { class: 'tiny danger', title: 'delete the artefact and its index row' }, ['delete']);
    on(drop, 'click', function () { deleteHistory(entry); });
    return el('tr', { class: picked ? 'selected' : '', 'data-kind': entry.kind, 'data-id': entry.id }, [
      el('td', {}, [entry.kind || '']),
      el('td', {}, [String(entry.id || '')]),
      el('td', {}, [String(entry.created_at || '').replace('T', ' ').slice(0, 19)]),
      el('td', { class: 'num' }, [R.bytes(entry.size_bytes)]),
      el('td', { title: entry.inputs_hash || '' }, [String(entry.inputs_hash || '').slice(0, 12)]),
      el('td', { class: 'dim small' }, [String(entry.notes || '')]),
      el('td', {}, [open]),
      el('td', {}, [drop])
    ]);
  }

  async function pickHistory(entry) {
    state.history.picked = entry;
    setValue('#history-entry-note', entry.notes || '');
    renderHistory();
    const note = $('#history-note');
    note.textContent = entry.kind + ' ' + entry.id + ' \u00b7 inputs ' +
      String(entry.inputs_hash || '').slice(0, 12) + ' \u00b7 ' + (entry.path || '');
    const box = $('#history-detail');
    clear(box);
    box.appendChild(el('p', { class: 'note' }, ['reading...']));
    try {
      const detail = await api.get(historyPath(entry) + '?detail=true');
      clear(box);
      box.appendChild(el('pre', { class: 'dump' }, [JSON.stringify(detail.detail || {}, null, 2)]));
    } catch (error) {
      clear(box);
      box.appendChild(el('p', { class: 'note' }, [R.describe(error)]));
    }
  }

  async function deleteHistory(entry) {
    const word = window.confirm
      ? window.confirm('delete ' + entry.kind + ' ' + entry.id + ' from the disk?') : true;
    if (!word) return;
    try {
      await api.del(historyPath(entry));
      toast('deleted ' + entry.kind + ' ' + entry.id, 'ok');
      await loadHistory();
    } catch (error) {
      // A session a plan was fitted to is refused, and the refusal is the useful part.
      fail(error);
    }
  }

  async function saveHistoryNote() {
    const entry = state.history.picked;
    if (!entry) { toast('open an entry first', 'bad'); return; }
    try {
      await api.put(historyPath(entry) + '/notes', { note: value('#history-entry-note', '') });
      toast('note saved', 'ok');
      await loadHistory();
    } catch (error) { fail(error); }
  }

  async function runHistoryDiff() {
    const left = value('#history-left', '');
    const right = value('#history-right', '');
    const chip = $('#history-diff-chip');
    if (!left || !right) { toast('pick the older and the newer entry', 'bad'); return; }
    chip.className = 'chip';
    chip.textContent = 'comparing...';
    try {
      const diff = await api.get('/api/history/diff', {
        kind: state.historyPicked || 'session', left: left, right: right
      });
      renderHistoryDiff(diff);
      const summary = diff.summary || {};
      chip.className = 'chip ' + (summary.verdict_kind || '');
      chip.textContent = (diff.kind || 'session') + ': ' + (summary.verdict || '?');
    } catch (error) {
      chip.className = 'chip bad';
      chip.textContent = 'the diff failed';
      fail(error);
    }
  }

  function renderHistoryDiff(diff) {
    const box = $('#history-diff');
    clear(box);
    const rows = diff.rows || [];
    const head = el('tr', {}, [
      el('th', {}, [diff.kind === 'plan' ? 'channel' : 'job']),
      el('th', { class: 'num' }, ['level dB']),
      el('th', { class: 'num' }, ['arrival ms']),
      el('th', { class: 'num' }, ['response dB']),
      el('th', {}, ['verdict']),
      el('th', {}, ['why'])
    ]);
    const table = el('table', { class: 'grid-table qc-table' }, [el('thead', {}, [head])]);
    const body = el('tbody', {}, []);
    rows.forEach(function (row) {
      const level = diff.kind === 'plan' ? row.gain_delta_db : row.level_delta_db;
      const arrival = diff.kind === 'plan' ? row.delay_delta_ms : row.arrival_delta_ms;
      const spectral = diff.kind === 'plan' ? row.rms_after_delta_db : row.spectral_rms_diff_db;
      body.appendChild(el('tr', {}, [
        el('td', {}, [String(diff.kind === 'plan' ? row.channel : row.job)]),
        el('td', { class: 'num' }, [R.signed(level, 1)]),
        el('td', { class: 'num' }, [R.signed(arrival, 2)]),
        el('td', { class: 'num' }, [R.signed(spectral, 1)]),
        el('td', {}, [chip(String(row.verdict || ''), row.verdict_kind)]),
        el('td', { class: 'dim small' }, [(row.reasons || []).join('; ') ||
          (diff.kind === 'plan' ? R.plural(row.filters_left || 0, 'filter') + ' \u2192 ' +
            R.plural(row.filters_right || 0, 'filter') : '')])
      ]));
    });
    table.appendChild(body);
    box.appendChild(table);
    const summary = diff.summary || {};
    box.appendChild(el('p', { class: 'note' }, [
      (diff.left || '') + ' \u2192 ' + (diff.right || '') + ': ' + (summary.verdict || '?') +
      (diff.inputs_same === false ? ' \u00b7 different inputs (different measurements)' : ''),
      'worst: ' + (summary.worst_job || summary.verdict || '-')
    ]));
  }

  async function runHistoryPrune(apply) {
    const body = {
      keep_last: Number(value('#history-keep-last', '10')) || 0,
      keep_days: value('#history-keep-days', '') ? Number(value('#history-keep-days', '0')) : null,
      dry_run: !apply
    };
    const chip = $('#history-prune-chip');
    chip.className = 'chip';
    chip.textContent = apply ? 'deleting...' : 'working out what is stale...';
    try {
      const plan = await api.post('/api/history/prune', body);
      chip.className = 'chip ' + (plan.count ? 'warn' : 'ok');
      chip.textContent = (apply ? 'deleted ' : 'would delete ') + R.plural(
        apply ? (plan.deleted || []).length : Number(plan.count || 0), 'entry');
      $('#history-prune-note').textContent = (plan.kept || []).length
        ? 'kept: ' + (plan.kept || []).slice(0, 6).map(function (row) {
          return row.kind + ' ' + row.id + ' (' + row.reason + ')';
        }).join(', ')
        : 'nothing is protected';
      if (apply) await loadHistory();
    } catch (error) {
      chip.className = 'chip bad';
      chip.textContent = 'prune failed';
      fail(error);
    }
  }

  function installHistoryButtons() {
    state.history.entries = [];
    on('#btn-history-refresh', 'click', function () { loadHistory(); });
    on('#history-kind', 'change', function () { loadHistory(); });
    on('#history-since', 'change', function () { loadHistory(); });
    on('#history-search', 'change', function () { loadHistory(); });
    on('#btn-history-diff', 'click', function () { runHistoryDiff(); });
    on('#btn-history-note', 'click', function () { saveHistoryNote(); });
    on('#btn-history-prune', 'click', function () { runHistoryPrune(false); });
    on('#btn-history-prune-apply', 'click', function () { runHistoryPrune(true); });
  }

  // ------------------------------------------------------------------ panels

  function showPanel(name) {
    state.panel = name;
    PANELS.forEach(function (panel) {
      const section = $('#panel-' + panel);
      const tab = $('.tab[data-tab="' + panel + '"]');
      if (section) section.classList.toggle('hidden', panel !== name);
      if (tab) {
        tab.setAttribute('aria-selected', panel === name ? 'true' : 'false');
        tab.id = 'tab-' + panel;
      }
    });
    if (name === 'results' && state.results) renderResults(state.results);
    if (name === 'plan') renderVerification();
    if (name === 'history' && !state.history.loaded) {
      state.history.loaded = true;
      loadHistory();
    }
    // A live read of the box is a daemon call, so it waits for the tab like the store listing
    // does - and unlike every other panel, it says so in the panel rather than guessing.
    if (name === 'history' && !state.device.loaded) {
      state.device.loaded = true;
      loadDevice();
    }
  }

  function installTabs() {
    $$('.tab').forEach(function (tab) {
      tab.addEventListener('click', function () { showPanel(tab.getAttribute('data-tab')); });
    });
    showPanel('rig');
  }

  function installHelp() {
    const help = $('#help');
    function show(visible) { help.classList.toggle('hidden', !visible); }
    on('#help-link', 'click', function (event) { event.preventDefault(); show(true); });
    on('#help-close', 'click', function () { show(false); });
    on(help, 'click', function (event) { if (event.target === help) show(false); });
    state.toggleHelp = function () {
      if (help.classList.contains('hidden')) show(true); else show(false);
    };
  }

  // ---------------------------------------------------------------- keyboard

  function installKeyboard() {
    document.addEventListener('keydown', function (event) {
      const typing = /^(INPUT|SELECT|TEXTAREA)$/.test(event.target.tagName || '');
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
        event.preventDefault();
        saveProfile();
        return;
      }
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.key === 'Escape') { $('#help').classList.add('hidden'); return; }
      if (event.key === '?') { event.preventDefault(); state.toggleHelp(); return; }
      if (event.shiftKey && /^[1-6]$/.test(event.key)) {
        event.preventDefault();
        showPanel(PANELS[Number(event.key) - 1]);
        return;
      }
      if (typing) return;
      const enabled = rigform.enabledChannels(state.rig || {});
      if (/^[1-9]$/.test(event.key)) {
        const name = enabled[Number(event.key) - 1];
        if (name) {
          event.preventDefault();
          measure({ channels: [name] }, 'measure ' + name);
        }
        return;
      }
      switch (event.key.toLowerCase()) {
        case 'a':
          event.preventDefault();
          measure({ channels: [] }, 'measure all');
          break;
        case 'x':
          cancelSession();
          break;
        case 's':
          event.preventDefault();
          saveProfile();
          break;
        case 'n':
          event.preventDefault();
          $('#btn-new-profile').click();
          break;
        case '.':
          if (state.lastAction) {
            event.preventDefault();
            measure(state.lastAction.body || {}, state.lastAction.label);
          }
          break;
        case 'o':
          // one keystroke from "measured" to "here are the filters, with the constraints I chose"
          event.preventDefault();
          showPanel('plan');
          runOptimizer();
          break;
        case 'v':
          event.preventDefault();
          showPanel('plan');
          measureThenVerify();
          break;
        case 'j':
        case 'k':
          moveSelection(event.key.toLowerCase() === 'j' ? 1 : -1);
          break;
        case 'r':
          redoSelected();
          break;
        default:
          break;
      }
    });
  }

  function cards() {
    return $$('#result-cards .card');
  }

  function selectedIndex() {
    const all = cards();
    for (let i = 0; i < all.length; i += 1) {
      if (all[i].classList.contains('selected')) return i;
    }
    return -1;
  }

  function moveSelection(step) {
    const all = cards();
    if (!all.length) return;
    const next = Math.min(Math.max(selectedIndex() + step, 0), all.length - 1);
    all.forEach(function (card, index) { card.classList.toggle('selected', index === next); });
    all[next].scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }

  function redoSelected() {
    const all = cards();
    const index = selectedIndex();
    if (index < 0 || !all.length) { toast('pick a measurement first (j / k)', 'bad'); return; }
    const job = all[index].getAttribute('data-job');
    const parts = String(job).split('@');
    measure({ channels: [parts[0]], positions: [parts[1]] }, 'redo ' + job);
  }

  global.minirew = Object.assign(global.minirew || {}, { ui: { boot: boot, state: state } });
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this);
