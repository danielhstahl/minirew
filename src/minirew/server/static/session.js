/*
  session.js - the live run as a reducer, so the progress table is a fold over the SSE stream.

  `reduce(state, event)` is pure: it returns a new state and an effect name when the caller
  has to go and ask for something (a refresh of the QC table, the plots once the run is
  over).  Keeping it pure is what makes "what does the browser show when the stream drops
  half-way, or replays from Last-Event-ID, or arrives out of order" a test instead of a
  Friday.  The same reducer rebuilds state from a finished run's `GET /api/sessions/{id}`,
  which is why a refreshed page looks the same as the one that watched the sweeps.
*/
(function (global) {
  'use strict';

  /** Events after which the stream is over (mirrors `minirew.server.progress`). */
  const TERMINAL = {
    session_completed: 'completed',
    session_completed_with_errors: 'completed_with_errors',
    session_failed: 'failed',
    session_cancelled: 'cancelled',
    stream_truncated: 'truncated'
  };
  const JOB_STATUS = {
    job_started: 'running',
    job_done: 'done',
    job_failed: 'failed',
    job_skipped: 'skipped'
  };
  /** The event log is a debug view; a 7-output x 4-position run should not grow it forever. */
  const LOG_LIMIT = 200;

  function initial(record) {
    const state = {
      id: (record && record.session_id) || '',
      profile: (record && record.profile) || '',
      status: (record && record.status) || 'queued',
      backend: (record && record.backend) || '',
      kinds: (record && record.kinds) || [],
      percent: (record && record.percent) || 0,
      jobsTotal: (record && record.jobs_total) || 0,
      jobsDone: (record && record.jobs_done) || 0,
      counts: (record && record.counts) || {},
      error: (record && record.error) || null,
      jobs: {},
      order: [],
      log: [],
      notes: [],
      terminal: false,
      sawStream: false
    };
    ((record && record.qc) || []).forEach(function (row) {
      state.order.push(row.job);
      state.jobs[row.job] = {
        job: row.job, status: row.status, qc: row, spl: row.spl_db, error: row.error
      };
    });
    ((record && record.jobs) || []).forEach(function (job) {
      if (!state.jobs[job.id]) {
        state.order.push(job.id);
        state.jobs[job.id] = { job: job.id, status: job.status };
      }
    });
    return state;
  }

  function log(state, event) {
    const entry = {
      seq: event.data && event.data.seq !== undefined ? event.data.seq : '',
      type: event.type,
      job: (event.data && event.data.job) || '',
      at: (event.data && event.data.ts) || ''
    };
    const lines = state.log.concat([entry]);
    return lines.length > LOG_LIMIT ? lines.slice(lines.length - LOG_LIMIT) : lines;
  }

  /**
   * `reduce(state, {type, data})` -> `{ state, effect }`.
   *
   * `effect` is `'refresh'` (the caller should re-read the session) or `'done'` (the run is
   * over: close the stream, fetch the plots).  A replayed or duplicated event is harmless:
   * every branch is an assignment, never an increment of a counter the server also owns.
   */
  function reduce(state, event) {
    const data = (event && event.data) || {};
    const type = event && event.type;
    const next = Object.assign({}, state, {
      jobs: Object.assign({}, state.jobs),
      order: state.order.slice(),
      notes: state.notes.slice(),
      sawStream: true
    });
    next.log = log(state, event || {});
    let effect = null;

    if (type === 'session_queued') {
      next.status = 'queued';
    } else if (type === 'session_started') {
      next.status = 'running';
      next.jobsTotal = data.jobs_total || (data.jobs || []).length || next.jobsTotal;
      next.kinds = data.kinds || next.kinds;
      next.backend = data.backend || next.backend;
      next.profile = data.profile || next.profile;
      (data.jobs || []).forEach(function (id) {
        if (next.order.indexOf(id) < 0) next.order.push(id);
        if (!next.jobs[id]) next.jobs[id] = { job: id, status: 'pending' };
      });
    } else if (JOB_STATUS[type]) {
      const id = data.job || '';
      const job = Object.assign({}, next.jobs[id] || { job: id });
      job.status = JOB_STATUS[type];
      if (data.qc) job.qc = data.qc;
      if (data.spl !== undefined) job.spl = data.spl;
      if (data.error) job.error = data.error;
      if (data.reason) job.reason = data.reason;
      next.jobs[id] = job;
      if (next.order.indexOf(id) < 0) next.order.push(id);
    } else if (type === 'progress') {
      next.jobsDone = data.jobs_done === undefined ? next.jobsDone : data.jobs_done;
      next.jobsTotal = data.jobs_total === undefined ? next.jobsTotal : data.jobs_total;
      next.percent = data.percent === undefined ? next.percent : data.percent;
    } else if (TERMINAL[type]) {
      next.status = data.status || TERMINAL[type];
      if (data.counts) next.counts = data.counts;
      if (data.percent !== undefined) next.percent = data.percent;
      next.percent = 100;
      next.terminal = true;
      if (data.error) next.error = data.error;
      if (data.warnings && data.warnings.length) next.notes = next.notes.concat(data.warnings);
      if (type === 'stream_truncated') {
        // The ring dropped events: the session resource is the truth again, and the note
        // says so instead of the table silently holding stale rows.
        next.terminal = false;
        next.notes.push('event stream truncated - re-read the session');
        effect = 'refresh';
      } else {
        effect = 'done';
      }
    } else {
      // plan_started/plan_done and anything a later release adds: keep it in the log only.
      effect = null;
    }
    return { state: next, effect: effect };
  }

  /** Table rows for the live panel, in the order the run planned them. */
  function rows(state) {
    return state.order.map(function (id) {
      const job = state.jobs[id] || { job: id, status: 'pending' };
      const qc = job.qc || {};
      return {
        job: id,
        channel: qc.channel || id.split('@')[0],
        position: qc.position || (id.split('@')[1] || ''),
        status: job.status,
        spl: qc.spl_db === undefined ? null : qc.spl_db,
        target: qc.target_db === undefined ? null : qc.target_db,
        errorDb: qc.error_db === undefined ? null : qc.error_db,
        peak: qc.peak_dbfs === undefined ? null : qc.peak_dbfs,
        snr: qc.snr_db === undefined ? null : qc.snr_db,
        verdict: qc.verdict || (job.status === 'running' ? 'running' : 'pending'),
        note: qc.note || job.error || job.reason || '',
        suggestedLevel: qc.suggested_level_dbfs === undefined ? null : qc.suggested_level_dbfs,
        retries: qc.clip_retries || 0,
        warnings: qc.warnings || []
      };
    });
  }

  /** How many of the planned jobs have a verdict yet (drives the tab badge). */
  function counts(state) {
    const out = { total: state.order.length || state.jobsTotal, done: 0, bad: 0 };
    state.order.forEach(function (id) {
      const job = state.jobs[id] || {};
      if (job.status === 'done' || job.status === 'skipped') out.done += 1;
      if (job.status === 'failed') out.bad += 1;
      else if (job.qc && (job.qc.verdict === 'clipped' || job.qc.verdict === 'no-signal')) out.bad += 1;
    });
    return out;
  }

  const live = {
    JOB_STATUS: JOB_STATUS,
    LOG_LIMIT: LOG_LIMIT,
    TERMINAL: TERMINAL,
    counts: counts,
    initial: initial,
    reduce: reduce,
    rows: rows
  };

  global.minirew = Object.assign(global.minirew || {}, { live: live });
  if (typeof module !== 'undefined' && module.exports) module.exports = live;
})(typeof globalThis !== 'undefined' ? globalThis : this);
