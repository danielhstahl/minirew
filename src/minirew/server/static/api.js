/*
  api.js - the console's only contact with the server.

  Three jobs: remember the bearer token, make a call, and open the SSE stream.  Nothing
  here knows what a measurement is; the vocabulary is the API's (docs/api.md), including
  its error envelope, so a failure says what the server actually said.
*/
(function (global) {
  'use strict';

  /** Where the token lives between visits (per browser, per origin). */
  const TOKEN_KEY = 'minirew.token';
  /** Event types the stream may send; the server's /api/version overrides this list. */
  const DEFAULT_EVENT_TYPES = [
    'session_queued', 'session_started', 'job_started', 'job_done', 'job_failed',
    'job_skipped', 'progress', 'plan_started', 'plan_done', 'session_completed',
    'session_completed_with_errors', 'session_failed', 'session_cancelled',
    'stream_truncated'
  ];

  let memoryToken = '';
  const tokenWatchers = [];

  function storage() {
    // Only a browser has a usable one (Node exposes a `localStorage` global that needs a
    // command-line file to work), and private mode can throw just by asking.
    if (typeof global.window === 'undefined') return null;
    try {
      return global.localStorage;
    } catch (err) {          // private mode, or a file:// origin: keep it in memory
      return null;
    }
  }

  function token() {
    const stored = storage();
    const saved = stored ? stored.getItem(TOKEN_KEY) : null;
    return saved || memoryToken;
  }

  function setToken(value) {
    memoryToken = String(value || '');
    const stored = storage();
    if (stored) {
      if (memoryToken) stored.setItem(TOKEN_KEY, memoryToken);
      else stored.removeItem(TOKEN_KEY);
    }
    tokenWatchers.forEach(function (fn) { fn(memoryToken); });
    return memoryToken;
  }

  function watchToken(fn) {
    tokenWatchers.push(fn);
  }

  /**
   * Pick a `#token=...` out of the address and clear it again.
   *
   * A fragment is the one place a URL can carry a secret without it landing in a server's
   * access log, which makes `http://laptop:8033/ui#token=...` a usable way to hand the
   * console to a phone without typing on its keyboard.
   */
  function tokenFromHash() {
    const hash = String(global.location && global.location.hash || '');
    const match = /[#&]token=([^&]*)/.exec(hash);
    if (!match) return '';
    const value = decodeURIComponent(match[1]);
    if (value) setToken(value);
    if (global.history && global.history.replaceState) {
      const clean = hash.replace(/[& #]token=[^&]*/, '').replace(/^#&?$/, '');
      global.history.replaceState(null, '', global.location.pathname + global.location.search + clean);
    }
    return value;
  }

  /** The envelope the API answers failures with (docs/api.md), as a real Error. */
  class ApiError extends Error {
    constructor(message, status, code, details, requestId) {
      super(message);
      this.name = 'ApiError';
      this.status = status;
      this.code = code || 'error';
      this.details = details || null;
      this.requestId = requestId || null;
    }
  }

  function describe(error) {
    if (!(error instanceof ApiError)) return String(error && error.message || error);
    let text = error.message;
    if (error.code && error.code !== 'invalid_request' && error.code !== 'error') {
      text += ' [' + error.code + ']';
    }
    return text;
  }

  /** One call: JSON in, JSON out, the envelope turned into an ApiError. */
  async function call(path, options) {
    const opts = options || {};
    const headers = Object.assign({}, opts.headers || {});
    const bearer = opts.token === undefined ? token() : opts.token;
    if (bearer) headers.Authorization = 'Bearer ' + bearer;
    let body = opts.body;
    if (body !== undefined && typeof body !== 'string') {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(body);
    }
    const response = await fetch(path, {
      method: opts.method || (body === undefined ? 'GET' : 'POST'),
      headers: headers,
      body: body
    });
    const text = await response.text();
    let payload = null;
    if (text) {
      try { payload = JSON.parse(text); } catch (err) { payload = { raw: text }; }
    }
    if (!response.ok) {
      const problem = (payload && payload.error) || {};
      throw new ApiError(
        problem.message || ('HTTP ' + response.status + ' ' + (problem.code || '')),
        response.status, problem.code, problem.details, problem.request_id
      );
    }
    return payload;
  }

  /**
   * The filename a `Content-Disposition` offers (`""` when it does not name one).
   */
  function filenameOf(disposition) {
    const match = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(String(disposition || ''));
    return match ? decodeURIComponent(match[1].trim()) : '';
  }

  /**
   * Fetch one artefact and hand it to the browser as a download.
   *
   * A plain link cannot carry the bearer token, and the API refuses a token in a query string
   * everywhere except the SSE stream (a query lands in access logs) - so the console fetches
   * with the header and gives the bytes to an `<a download>`. The name is the one the server
   * offered, which for a plan's artefacts is content-addressed: the file on disk says which
   * plan it came from, and a re-plan cannot overwrite it with different bytes.
   */
  async function download(path, options) {
    const opts = options || {};
    const headers = Object.assign({}, opts.headers || {});
    const bearer = opts.token === undefined ? token() : opts.token;
    if (bearer) headers.Authorization = 'Bearer ' + bearer;
    const response = await fetch(path, { method: 'GET', headers: headers });
    if (!response.ok) {
      const text = await response.text();
      let problem = {};
      try { problem = (JSON.parse(text) || {}).error || {}; } catch (err) { problem = {}; }
      throw new ApiError(
        problem.message || ('HTTP ' + response.status),
        response.status, problem.code, problem.details, problem.request_id
      );
    }
    const name = opts.filename || filenameOf(response.headers.get('content-disposition')) ||
      String(path).split('/').pop().split('?')[0];
    if (typeof document === 'undefined' || typeof URL === 'undefined' || !URL.createObjectURL) {
      // No browser (a node check): the fetch and the name are the parts worth testing.
      return { name: name, bytes: 0, skipped: true };
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = name;
    anchor.style.display = 'none';
    document.body.appendChild(anchor);
    anchor.click();
    document.body.removeChild(anchor);
    global.setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    return { name: name, bytes: blob.size };
  }

  const api = {
    get: function (path, options) { return call(path, options); },
    post: function (path, body, options) {
      return call(path, Object.assign({ method: 'POST', body: body === undefined ? {} : body },
        options || {}));
    },
    put: function (path, body, options) {
      return call(path, Object.assign({ method: 'PUT', body: body === undefined ? {} : body },
        options || {}));
    },
    patch: function (path, body, options) {
      return call(path, Object.assign({ method: 'PATCH', body: body === undefined ? {} : body },
        options || {}));
    },
    del: function (path) { return call(path, { method: 'DELETE' }); },
    download: function (path, options) { return download(path, options); }
  };

  /**
   * The session's SSE stream.
   *
   * `EventSource` cannot set headers, so the token goes in the query - the one route where
   * the API allows that (see `minirew.server.auth.require_token_for_stream`).
   * Returns a `close()` handle; the server ends the stream after the terminal event, and a
   * dropped connection resumes from the last `id:` on its own.
   */
  function openStream(sessionId, handlers, eventTypes) {
    const types = eventTypes && eventTypes.length ? eventTypes : DEFAULT_EVENT_TYPES;
    const query = token() ? '?access_token=' + encodeURIComponent(token()) : '';
    const source = new EventSource(
      '/api/sessions/' + encodeURIComponent(sessionId) + '/events' + query
    );
    function deliver(type, frame) {
      let data = {};
      try { data = JSON.parse(frame.data || '{}'); } catch (err) { data = { raw: frame.data }; }
      if (handlers.onEvent) handlers.onEvent({ type: type, data: data, lastEventId: frame.lastEventId });
      if (handlers[type]) handlers[type](data);
    }
    types.forEach(function (type) {
      source.addEventListener(type, function (frame) { deliver(type, frame); });
    });
    if (handlers.onOpen) source.onopen = handlers.onOpen;
    source.onerror = function () {
      // The stream closes by itself after the terminal event; anything else is a drop,
      // and EventSource is already retrying with Last-Event-ID.
      if (handlers.onError) handlers.onError(source.readyState);
      if (source.readyState === 2 && handlers.onClosed) handlers.onClosed();
    };
    return {
      source: source,
      close: function () { try { source.close(); } catch (err) { /* already gone */ } }
    };
  }

  // ---------------------------------------------------------------- formatting
  // One number format everywhere, so the live table, the results cards and the CSV a
  // user downloads later all say "74.8 dB" and not "74.800000001".

  function num(value, digits) {
    if (value === null || value === undefined || value === '' || !isFinite(value)) return '-';
    return Number(value).toFixed(digits === undefined ? 1 : digits);
  }

  function signed(value, digits) {
    if (value === null || value === undefined || value === '' || !isFinite(value)) return '-';
    const n = Number(value);
    return (n >= 0 ? '+' : '') + n.toFixed(digits === undefined ? 1 : digits);
  }

  function hz(value) {
    if (value === null || value === undefined || !isFinite(value)) return '-';
    return value >= 1000 ? (value / 1000).toFixed(value >= 10000 ? 0 : 1) + 'k' : String(Math.round(value));
  }

  function stamp(iso) {
    if (!iso) return '';
    const date = new Date(iso);
    if (isNaN(date.getTime())) return String(iso);
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function bytes(size) {
    if (!size) return '';
    if (size < 1024) return size + ' B';
    if (size < 1048576) return (size / 1024).toFixed(0) + ' kB';
    return (size / 1048576).toFixed(1) + ' MB';
  }

  function plural(n, one, many) { return n + ' ' + (n === 1 ? one : (many || one + 's')); }

  global.minirew = Object.assign(global.minirew || {}, {
    ApiError: ApiError,
    DEFAULT_EVENT_TYPES: DEFAULT_EVENT_TYPES,
    api: api,
    bytes: bytes,
    describe: describe,
    download: download,
    filenameOf: filenameOf,
    hz: hz,
    num: num,
    openStream: openStream,
    plural: plural,
    setToken: setToken,
    signed: signed,
    stamp: stamp,
    token: token,
    tokenFromHash: tokenFromHash,
    watchToken: watchToken
  });

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = global.minirew;
  }
})(typeof globalThis !== 'undefined' ? globalThis : this);
