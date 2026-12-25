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

  const FLEX_OUTPUTS = 8;
  const PANELS = ['rig', 'measure', 'live', 'results'];
  const HEALTH_POLL_MS = 5000;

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
    panel: 'rig'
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
  }

  function fillSelects() {
    const version = state.version || {};
    fill('#f-output-device', null);
    options('select[data-key="mic_capsule"]', version.mic_capsules || ['left', 'right', 'first', 'mean']);
    options('select[data-key="spl_weighting"]', version.spl_weightings || ['z', 'a', 'c']);
    options('select[data-key="spl_time_weight"]', version.spl_time_weights || ['fast', 'slow']);
    state.kinds = ['ir'];
    const kinds = version.measurement_kinds || ['level', 'sweep', 'ir'];
    clear($('#kinds-picker .chips'));
    kinds.forEach(function (kind) {
      $('#kinds-picker .chips').appendChild(check(kind, kind, state.kinds.indexOf(kind) >= 0));
    });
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
      (payload.sessions || []).slice().reverse().slice(0, 25).forEach(function (record) {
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
      links.appendChild(el('a', {
        href: '/api/sessions/' + encodeURIComponent(record.session_id) + '/artifacts/' +
          encodeURIComponent(slugOf(qc.job)) + '/' + encodeURIComponent(name) + '?access_token=' +
          encodeURIComponent(R.token()),
        target: '_blank', rel: 'noopener'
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
      if (event.shiftKey && /^[1-4]$/.test(event.key)) {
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
