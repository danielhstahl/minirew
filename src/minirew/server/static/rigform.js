/*
  rigform.js - the rig document as a form, and back again.

  The rig document is the schema (the same JSON `minirew measure --rig` reads and
  `POST /api/profiles` validates), so this file does not invent a second model: it keeps
  the loaded document and writes the form's values onto it.  Fields the form does not show
  (`alignment`, `calibration_file`, `reference_output`, ...) are therefore carried through
  untouched instead of being silently dropped by the editor - the failure mode where a GUI
  quietly loses half a rig file is the one worth avoiding.

  Everything here is pure data in, data out (no `document`), so it is testable from node.
*/
(function (global) {
  'use strict';

  /**
   * Reference sweeps per channel kind, mirroring `minirew.signals.SweepSpec.for_kind`
   * (tests/test_web_js.py pins the two against each other).
   */
  const KIND_SWEEPS = {
    satellite: { fstart: 100.0, fend: 20000.0, duration_s: 6.0, level_dbfs: -20.0 },
    sub: { fstart: 10.0, fend: 150.0, duration_s: 8.0, level_dbfs: -20.0 },
    full: { fstart: 20.0, fend: 20000.0, duration_s: 8.0, level_dbfs: -20.0 }
  };

  /** Fields the editor writes back onto the rig document. */
  const SCALAR_KEYS = [
    'name', 'samplerate', 'blocksize', 'output_device', 'input_device', 'input_channels',
    'mic_capsule', 'spl_weighting', 'spl_time_weight', 'ir_length_s', 'min_snr_db',
    'max_clip_retries', 'clip_retry_step_db', 'noise_floor_s'
  ];
  const NUMBER_KEYS = {
    samplerate: 1, blocksize: 1, input_channels: 1, ir_length_s: 1, min_snr_db: 1,
    max_clip_retries: 1, clip_retry_step_db: 1, noise_floor_s: 1,
    output: 1, spl_target_db: 1, fstart: 1, fend: 1, duration_s: 1, level_dbfs: 1,
    x: 1, y: 1, z: 1
  };
  const KIND_GROUPS = { satellite: 'mains', sub: 'subs', full: 'full' };

  /** A starter rig for "new profile": two satellites and the MLP, nothing else invented. */
  function blankRig(name) {
    return {
      name: name || 'new-rig',
      samplerate: 48000,
      blocksize: 256,
      output_device: 'Flex HT',
      input_device: 'UMIK-2',
      input_channels: 1,
      mic_capsule: 'left',
      spl_weighting: 'c',
      spl_time_weight: 'slow',
      smoothing: ['1/12', '1/6', '1/3'],
      ir_length_s: 0.4,
      min_snr_db: 20.0,
      max_clip_retries: 2,
      clip_retry_step_db: 6.0,
      noise_floor_s: 0.5,
      positions: [{ name: 'mlp', xyz_m: [0, 0, 1.1], note: 'main listening position' }],
      channels: [
        channelAt(1, 'L', 'satellite', [-1.5, 2.6, 0.9]),
        channelAt(2, 'R', 'satellite', [1.5, 2.6, 0.9])
      ],
      notes: ''
    };
  }

  function channelAt(output, name, kind, position) {
    const sweep = KIND_SWEEPS[kind] || KIND_SWEEPS.satellite;
    return {
      name: name,
      output: output,
      kind: kind || 'satellite',
      group: KIND_GROUPS[kind] || 'mains',
      spl_target_db: 75.0,
      enabled: true,
      sweep: {
        fstart: sweep.fstart, fend: sweep.fend,
        duration_s: sweep.duration_s, level_dbfs: sweep.level_dbfs
      },
      position_m: position || null,
      notes: ''
    };
  }

  function emptyChannel(index, kind) {
    return channelAt(index + 1, 'CH' + (index + 1), kind || 'satellite', null);
  }

  function emptyPosition(index) {
    return { name: 'pos' + (index + 1), xyz_m: [0, 0, 1.1], note: '' };
  }

  /** The sweep row for a channel, always present (a channel without one is a display bug). */
  function sweepOf(channel) {
    const kind = (channel && channel.kind) || 'satellite';
    const base = KIND_SWEEPS[kind] || KIND_SWEEPS.satellite;
    const sweep = Object.assign({}, base, (channel && channel.sweep) || {});
    return {
      fstart: number(sweep.fstart, base.fstart),
      fend: number(sweep.fend, base.fend),
      duration_s: number(sweep.duration_s, base.duration_s),
      level_dbfs: number(sweep.level_dbfs, base.level_dbfs)
    };
  }

  /** One row per channel, as the table wants it (strings, in table order). */
  function channelRows(rig) {
    return (rig.channels || []).map(function (channel) {
      const sweep = sweepOf(channel);
      const position = channel.position_m || [];
      return {
        name: text(channel.name),
        output: number(channel.output, 1),
        kind: text(channel.kind, 'satellite'),
        group: text(channel.group, ''),
        spl_target_db: number(channel.spl_target_db, 75),
        enabled: channel.enabled !== false,
        fstart: sweep.fstart,
        fend: sweep.fend,
        duration_s: sweep.duration_s,
        level_dbfs: sweep.level_dbfs,
        x: number(position[0], ''),
        y: number(position[1], ''),
        z: number(position[2], ''),
        notes: text(channel.notes, '')
      };
    });
  }

  function positionRows(rig) {
    return (rig.positions || []).map(function (position) {
      const xyz = position.xyz_m || [];
      return {
        name: text(position.name),
        x: number(xyz[0], 0),
        y: number(xyz[1], 0),
        z: number(xyz[2], 1.1),
        note: text(position.note, '')
      };
    });
  }

  /**
   * Write the form back onto `rig` and return the new document.
   *
   * `values` are the scalars (see SCALAR_KEYS), the channel rows and the position rows;
   * anything in `rig` that the form does not show is kept verbatim.
   */
  function applyForm(rig, form) {
    const out = Object.assign({}, rig || {});
    const values = form.values || {};
    SCALAR_KEYS.forEach(function (key) {
      if (values[key] === undefined) return;
      out[key] = NUMBER_KEYS[key] ? number(values[key], out[key]) : values[key];
    });
    if (Array.isArray(values.smoothing)) out.smoothing = values.smoothing.slice();
    if (Array.isArray(form.channels)) {
      out.channels = form.channels.map(function (row, index) {
        return channelFromRow(row, index, (rig.channels || [])[index] || {});
      });
    }
    if (Array.isArray(form.positions)) {
      out.positions = form.positions.map(positionFromRow);
    }
    if (!out.positions || !out.positions.length) out.positions = [emptyPosition(0)];
    return out;
  }

  function channelFromRow(row, index, previous) {
    const base = Object.assign({}, previous || {}, row || {});
    const kind = text(row.kind, base.kind || 'satellite');
    const channel = {
      name: text(row.name, 'CH' + (index + 1)),
      output: number(row.output, index + 1),
      kind: kind,
      group: text(row.group, KIND_GROUPS[kind] || 'mains'),
      spl_target_db: number(row.spl_target_db, 75),
      enabled: row.enabled !== false && row.enabled !== 'false',
      notes: text(row.notes, base.notes || '')
    };
    const reference = KIND_SWEEPS[kind] || KIND_SWEEPS.satellite;
    const before = (previous && previous.sweep) || {};
    // Only write the sweep the row actually shows: leaving a sub's custom sweep alone is
    // the difference between "edited the name" and "silently re-swept a different band".
    channel.sweep = {
      fstart: number(row.fstart, number(before.fstart, reference.fstart)),
      fend: number(row.fend, number(before.fend, reference.fend)),
      duration_s: number(row.duration_s, number(before.duration_s, reference.duration_s)),
      level_dbfs: number(row.level_dbfs, number(before.level_dbfs, reference.level_dbfs))
    };
    const xyz = [row.x, row.y, row.z];
    channel.position_m = xyz.every(function (v) { return v === '' || v === null || v === undefined; })
      ? null
      : [number(xyz[0], 0), number(xyz[1], 0), number(xyz[2], 1.1)];
    return channel;
  }

  function positionFromRow(row, index) {
    return {
      name: text(row.name, 'pos' + (index + 1)),
      xyz_m: [number(row.x, 0), number(row.y, 0), number(row.z, 1.1)],
      note: text(row.note, '')
    };
  }

  /**
   * Preflight the same rules `Rig.validate` enforces, so a bad profile fails in the form
   * instead of as an error envelope after Save.  The server still has the last word - this
   * is only so the message arrives while the operator can still see the field.
   */
  function problems(rig) {
    const out = [];
    if (!text(rig.name)) out.push('the rig needs a name');
    const channels = rig.channels || [];
    if (!channels.length) out.push('no outputs to measure');
    const names = channels.map(function (c) { return text(c.name); });
    if (names.some(function (n, i) { return !n || names.indexOf(n) !== i; })) {
      out.push('channel names must be present and unique');
    }
    const outputs = channels
      .filter(function (c) { return c.enabled !== false; })
      .map(function (c) { return Number(c.output); });
    if (outputs.some(function (o, i) { return outputs.indexOf(o) !== i; })) {
      out.push('two enabled outputs share a Flex HT output number');
    }
    if (!channels.some(function (c) { return c.enabled !== false; })) {
      out.push('every output is disabled');
    }
    const positions = (rig.positions || []).map(function (p) { return text(p.name); });
    if (!positions.length) out.push('no mic positions');
    if (positions.some(function (p, i) { return !p || positions.indexOf(p) !== i; })) {
      out.push('mic position names must be present and unique');
    }
    const rate = Number(rig.samplerate) || 0;
    if (rate < 8000 || rate > 192000) out.push('samplerate must be between 8000 and 192000');
    channels.forEach(function (channel) {
      const sweep = sweepOf(channel);
      if (sweep.fend >= rate / 2) {
        out.push(text(channel.name) + ': sweep top ' + sweep.fend + ' Hz is above Nyquist');
      }
      if (sweep.fstart <= 0) out.push(text(channel.name) + ': sweep bottom must be above 0 Hz');
      if (sweep.duration_s <= 0) out.push(text(channel.name) + ': sweep duration must be positive');
    });
    return out;
  }

  /** One line for the Measure panel: what this profile actually measures. */
  function describe(rig) {
    const enabled = (rig.channels || []).filter(function (c) { return c.enabled !== false; });
    const subs = enabled.filter(function (c) { return c.kind === 'sub'; }).length;
    const jobs = enabled.length * (rig.positions || []).length;
    return 'rig ' + (rig.name || '?') + ': ' + (enabled.length - subs) + ' satellite(s) + ' +
      subs + ' sub(s) at ' + (rig.samplerate || 48000) + ' Hz, ' +
      (rig.positions || []).length + ' position(s) = ' + jobs + ' sweeps per run';
  }

  /**
   * The `POST /api/sessions` body for a click.
   *
   * `kinds` defaults to `ir` (the full chain); `level_dbfs` is only sent when the operator
   * typed one, so the profile's own play level stays in charge otherwise.
   */
  function sessionBody(profile, options) {
    const opts = options || {};
    const body = {};
    if (profile) body.profile = profile;
    if (opts.positions && opts.positions.length) body.positions = opts.positions;
    if (opts.channels && opts.channels.length) body.channels = opts.channels;
    if (opts.kinds && opts.kinds.length) body.kinds = opts.kinds;
    if (opts.level_dbfs !== null && opts.level_dbfs !== undefined && opts.level_dbfs !== '') {
      body.level_dbfs = Number(opts.level_dbfs);
    }
    if (opts.run_id) body.run_id = opts.run_id;
    if (opts.resume) body.resume = true;
    return body;
  }

  /** Every enabled channel name (what "measure all" sends, i.e. nothing at all). */
  function enabledChannels(rig) {
    return (rig.channels || [])
      .filter(function (c) { return c.enabled !== false; })
      .map(function (c) { return c.name; });
  }

  function kindSweep(kind) {
    return Object.assign({}, KIND_SWEEPS[kind] || KIND_SWEEPS.satellite);
  }

  function text(value, fallback) {
    return value === null || value === undefined ? (fallback === undefined ? '' : fallback)
      : String(value);
  }

  function number(value, fallback) {
    if (value === null || value === undefined || value === '') return fallback === undefined ? '' : fallback;
    const n = Number(value);
    return isNaN(n) ? (fallback === undefined ? '' : fallback) : n;
  }

  const rigform = {
    KIND_GROUPS: KIND_GROUPS,
    KIND_SWEEPS: KIND_SWEEPS,
    NUMBER_KEYS: NUMBER_KEYS,
    SCALAR_KEYS: SCALAR_KEYS,
    applyForm: applyForm,
    blankRig: blankRig,
    channelAt: channelAt,
    channelRows: channelRows,
    describe: describe,
    emptyChannel: emptyChannel,
    emptyPosition: emptyPosition,
    enabledChannels: enabledChannels,
    kindSweep: kindSweep,
    number: number,
    positionRows: positionRows,
    problems: problems,
    sessionBody: sessionBody,
    sweepOf: sweepOf
  };

  global.minirew = Object.assign(global.minirew || {}, { rigform: rigform });
  if (typeof module !== 'undefined' && module.exports) module.exports = rigform;
})(typeof globalThis !== 'undefined' ? globalThis : this);
