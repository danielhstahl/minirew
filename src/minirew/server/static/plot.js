/*
  plot.js - the two plots under each measurement: smoothed magnitude and the impulse response.

  Canvas, no library, about 100 lines of drawing.  The data comes from
  `GET /api/sessions/{id}/plots/{job}`, already decimated (extremes preserved, see
  `minirew.server.plots`), so all this has to do is map log-frequency and dB to pixels and
  draw a polyline that stays readable at phone width.

  The pure mapping helpers are exported separately because they are the parts worth pinning
  in a test: a log axis whose ticks are wrong looks fine and lies quietly.
*/
(function (global) {
  'use strict';

  const PAD = { left: 34, right: 8, top: 8, bottom: 18 };
  const COLORS = {
    grid: 'rgba(128, 148, 170, 0.22)',
    axis: 'rgba(128, 148, 170, 0.55)',
    text: 'rgba(160, 175, 192, 0.9)',
    curve: '#58b7ff',
    ir: '#46c98b',
    marker: '#ffcc5c'
  };
  /**
   * Measured / target / predicted / measured-post-EQ, in that order: the four curves the
   * optimiser view draws together. Fixed colours, so "blue is what the room did" means the
   * same thing on every card and on every reload.
   */
  const SERIES_COLORS = ['#58b7ff', '#ffcc5c', '#46c98b', '#ff8fb1', '#b48cff', '#7fe3ff'];
  const SERIES_DASHES = [[], [6, 3], [], [2, 3]];

  // ----------------------------------------------------------------- pure maths

  /** `1-2-5` per decade frequency ticks inside the band, as numbers. */
  function logTicks(minHz, maxHz) {
    const out = [];
    for (let exponent = -1; exponent <= 6; exponent += 1) {
      [1, 2, 5].forEach(function (mantissa) {
        const value = mantissa * Math.pow(10, exponent);
        if (value >= minHz && value <= maxHz) out.push(value);
      });
    }
    if (!out.length) out.push(minHz, maxHz);
    return out;
  }

  /** A frequency label a human can read at 320 px wide. */
  function tickLabel(hzValue) {
    if (hzValue >= 1000) {
      const k = hzValue / 1000;
      return (k >= 10 ? String(Math.round(k)) : String(k).replace(/\.0$/, '')) + 'k';
    }
    return String(Math.round(hzValue));
  }

  /** dB grid step that gives roughly `target` lines (6 dB reads best, 40 lines does not). */
  function dbStep(span, target) {
    const want = span / (target || 6);
    const steps = [1, 2, 3, 6, 12, 24, 48];
    for (let i = 0; i < steps.length; i += 1) {
      if (steps[i] >= want) return steps[i];
    }
    return steps[steps.length - 1];
  }

  /**
   * dB bounds for a curve: padded to the grid step, floored at `floor` dB below the top.
   *
   * A fixed -60 dB floor makes a clean 5 dB trace a flat line, and a trace that touches
   * the edge looks like the plot is broken; both come from the axis not being about *this*
   * curve. The floor still limits how far a -120 dBFS bin can drag the axis.
   */
  function dbBounds(values, floorSpan) {
    let lo = Infinity;
    let hi = -Infinity;
    (values || []).forEach(function (v) {
      const n = Number(v);
      if (!isFinite(n)) return;
      if (n < lo) lo = n;
      if (n > hi) hi = n;
    });
    if (!isFinite(lo) || !isFinite(hi)) { lo = -12; hi = 12; }
    const raw = Math.max(12, Math.min(hi - lo, floorSpan || 60));
    const step = dbStep(raw);
    // Round the span up to whole grid lines: otherwise the bottom of the curve is cut off
    // and the reader mistakes the cut for a driver that stops working.
    const span = Math.ceil(raw / step) * step;
    const top = Math.ceil(hi / step) * step;
    return { lo: top - span, hi: top, step: step, span: span };
  }

  /** `v` in [min,max] to a pixel column (log frequency, `pad` inside the box). */
  function xForLog(v, min, max, width, padLeft, padRight) {
    const left = padLeft === undefined ? PAD.left : padLeft;
    const right = padRight === undefined ? PAD.right : padRight;
    const lo = Math.log(Math.max(min, 1e-3));
    const hi = Math.log(Math.max(max, min * 1.001));
    const t = (Math.log(Math.min(Math.max(v, min), max)) - lo) / (hi - lo);
    return left + t * Math.max(1, width - left - right);
  }

  /** `v` in [lo,hi] to a pixel row (dB, higher dB is higher up). */
  function yForDb(v, lo, hi, height, padTop, padBottom) {
    const top = padTop === undefined ? PAD.top : padTop;
    const bottom = padBottom === undefined ? PAD.bottom : padBottom;
    const span = (hi - lo) || 1;
    const t = (Number(v) - lo) / span;
    return height - bottom - t * Math.max(1, height - top - bottom);
  }

  /** `t` in [0,maxMs] to a pixel column (linear time). */
  function xForMs(t, maxMs, width, padLeft, padRight) {
    const left = padLeft === undefined ? PAD.left : padLeft;
    const right = padRight === undefined ? PAD.right : padRight;
    const t2 = Math.min(Math.max(t, 0), maxMs || 1);
    return left + (t2 / (maxMs || 1)) * Math.max(1, width - left - right);
  }

  // ------------------------------------------------------------------ the canvas

  /** Size the canvas to its CSS box at device resolution (crisp on a phone). */
  function surface(canvas) {
    const box = canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { width: 0, height: 0 };
    const ratio = global.devicePixelRatio || 1;
    const width = Math.max(120, Math.round(box.width || canvas.width || 320));
    const height = Math.max(80, Math.round(box.height || canvas.height || 200));
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    const ctx = canvas.getContext('2d');
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, width, height);
    return { ctx: ctx, width: width, height: height };
  }

  function frame(ctx, box, bounds, xs, labels) {
    const style = getComputedStyleSafe();
    ctx.lineWidth = 1;
    ctx.font = '10px ui-monospace, monospace';
    ctx.textBaseline = 'middle';
    for (let db = bounds.lo; db <= bounds.hi + 1e-9; db += bounds.step) {
      const y = yForDb(db, bounds.lo, bounds.hi, box.height);
      ctx.strokeStyle = style.grid;
      ctx.beginPath();
      ctx.moveTo(PAD.left, y);
      ctx.lineTo(box.width - PAD.right, y);
      ctx.stroke();
      ctx.fillStyle = style.text;
      ctx.textAlign = 'right';
      ctx.fillText(String(Math.round(db)), PAD.left - 4, y);
    }
    ctx.textAlign = 'center';
    xs.forEach(function (value, index) {
      const x = typeof value === 'number' ? value : value.x;
      const label = typeof value === 'number' ? labels[index] : value.label;
      ctx.strokeStyle = style.grid;
      ctx.beginPath();
      ctx.moveTo(x, PAD.top);
      ctx.lineTo(x, box.height - PAD.bottom);
      ctx.stroke();
      ctx.fillStyle = style.text;
      ctx.fillText(label, x, box.height - PAD.bottom / 2);
    });
  }

  function getComputedStyleSafe() {
    return COLORS;
  }

  function polyline(ctx, points, color, width) {
    if (points.length < 2) return;
    ctx.strokeStyle = color;
    ctx.lineWidth = width || 1.4;
    ctx.lineJoin = 'round';
    ctx.beginPath();
    ctx.moveTo(points[0][0], points[0][1]);
    for (let i = 1; i < points.length; i += 1) ctx.lineTo(points[i][0], points[i][1]);
    ctx.stroke();
  }

  /**
   * Magnitude plot: log frequency, dB, the curve's own dB window.
   * `band` optionally shades the sweep's own band so an out-of-band roll-off reads as
   * "the sweep never went there" instead of "the speaker is broken".
   */
  function magnitude(canvas, payload, options) {
    if (!canvas || !payload) return null;
    const opts = options || {};
    const box = surface(canvas);
    const freqs = payload.freqs || [];
    const dbs = payload.db || [];
    if (!freqs.length) {
      note(box.ctx, box, 'no curve');
      return null;
    }
    const lo = payload.band_hz ? Math.max(10, payload.band_hz[0]) : Math.min.apply(null, freqs);
    const hi = payload.band_hz ? Math.min(24000, payload.band_hz[1]) : Math.max.apply(null, freqs);
    const bounds = dbBounds(dbs, opts.span || 60);
    const ticks = logTicks(Math.max(10, lo * 0.9), Math.min(24000, hi * 1.1));
    frame(box.ctx, box, bounds, ticks.map(function (t) {
      return { x: xForLog(t, ticks[0], ticks[ticks.length - 1], box.width), label: tickLabel(t) };
    }));
    const first = ticks[0];
    const last = ticks[ticks.length - 1];
    const points = [];
    for (let i = 0; i < freqs.length; i += 1) {
      const db = Number(dbs[i]);
      if (!isFinite(db)) continue;
      points.push([
        xForLog(freqs[i], first, last, box.width),
        yForDb(Math.max(db, bounds.lo), bounds.lo, bounds.hi, box.height)
      ]);
    }
    polyline(box.ctx, points, opts.color || COLORS.curve, 1.5);
    caption(box.ctx, box, opts.caption || '');
    return { bounds: bounds, points: points.length };
  }

  /** Impulse response plot: ms from the window start, dB relative to the peak. */
  function impulse(canvas, payload, options) {
    if (!canvas || !payload) return null;
    const opts = options || {};
    const box = surface(canvas);
    const times = payload.t_ms || [];
    const dbs = payload.db || [];
    if (!times.length) {
      note(box.ctx, box, 'no impulse response');
      return null;
    }
    const maxMs = Math.max(times[times.length - 1], 1);
    const bounds = dbBounds(dbs.filter(function (v) { return Number(v) > -119; }), 60);
    const ticks = [];
    const stepMs = niceStep(maxMs);
    for (let t = 0; t <= maxMs + 1e-9; t += stepMs) {
      ticks.push({ x: xForMs(t, maxMs, box.width), label: String(Math.round(t)) });
    }
    frame(box.ctx, box, bounds, ticks);
    const points = times.map(function (t, i) {
      return [
        xForMs(t, maxMs, box.width),
        yForDb(Math.max(Number(dbs[i]), bounds.lo), bounds.lo, bounds.hi, box.height)
      ];
    });
    polyline(box.ctx, points, opts.color || COLORS.ir, 1.2);
    if (isFinite(Number(payload.arrival_ms))) {
      const x = xForMs(Number(payload.arrival_ms), maxMs, box.width);
      box.ctx.strokeStyle = COLORS.marker;
      box.ctx.setLineDash([3, 3]);
      box.ctx.beginPath();
      box.ctx.moveTo(x, PAD.top);
      box.ctx.lineTo(x, box.height - PAD.bottom);
      box.ctx.stroke();
      box.ctx.setLineDash([]);
    }
    caption(box.ctx, box, opts.caption || '');
    return { bounds: bounds, points: points.length };
  }

  function niceStep(maxMs) {
    const candidates = [0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000];
    for (let i = 0; i < candidates.length; i += 1) {
      if (maxMs / candidates[i] <= 6) return candidates[i];
    }
    return 2000;
  }

  /**
   * Several magnitude curves on one log-frequency / dB grid, with a legend.
   *
   * This is what the optimiser view needs: *measured*, *target*, *predicted post-EQ* and -
   * once the preset has been loaded and the room re-measured - *measured post-EQ*, all four
   * against the same dB window, because the whole point of the screen is comparing them.
   * The band is the union of the series (each one is already decimated server-side), and
   * every series may bring its own frequency grid, so a plan's ~200-point decimated curve
   * and a verification's own grid can share a plot.
   *
   * `series` items: `{ name, freqs, db, color, dash }`.
   */
  function curves(canvas, series, options) {
    const list = (series || []).filter(function (item) {
      return item && item.freqs && item.freqs.length > 1 && item.db && item.db.length > 1;
    });
    if (!canvas) return null;
    const box = surface(canvas);
    if (!list.length) {
      note(box.ctx, box, 'no curves');
      return null;
    }
    const opts = options || {};
    const grid = bandOf(list, opts.band_hz);
    const dbs = [];
    list.forEach(function (item) {
      for (let i = 0; i < item.db.length; i += 1) {
        const value = Number(item.db[i]);
        if (isFinite(value) && value > -119) dbs.push(value);
      }
    });
    const bounds = dbBounds(dbs, opts.span || 60);
    const ticks = logTicks(grid[0] * 0.9, grid[1] * 1.1);
    const first = ticks[0];
    const last = ticks[ticks.length - 1];
    frame(box.ctx, box, bounds, ticks.map(function (t) {
      return { x: xForLog(t, first, last, box.width), label: tickLabel(t) };
    }));
    list.forEach(function (item, index) {
      const points = [];
      for (let i = 0; i < item.freqs.length; i += 1) {
        const db = Number(item.db[i]);
        if (!isFinite(db)) continue;
        points.push([
          xForLog(item.freqs[i], first, last, box.width),
          yForDb(Math.max(db, bounds.lo), bounds.lo, bounds.hi, box.height)
        ]);
      }
      box.ctx.setLineDash(item.dash || []);
      polyline(box.ctx, points, item.color || SERIES_COLORS[index % SERIES_COLORS.length],
        item.width || 1.5);
      box.ctx.setLineDash([]);
    });
    legend(box.ctx, box, list);
    caption(box.ctx, box, opts.caption || '');
    return { bounds: bounds, series: list.length, points: dbs.length };
  }

  /** The frequency band every series together covers (`band_hz` wins when given). */
  function bandOf(series, band) {
    if (band && band.length === 2) {
      return [Math.max(10, Number(band[0])), Math.min(24000, Number(band[1]))];
    }
    let lo = Infinity;
    let hi = -Infinity;
    (series || []).forEach(function (item) {
      (item.freqs || []).forEach(function (f) {
        const value = Number(f);
        if (!isFinite(value)) return;
        lo = Math.min(lo, value);
        hi = Math.max(hi, value);
      });
    });
    if (!isFinite(lo) || !isFinite(hi) || lo >= hi) return [20, 20000];
    return [Math.max(10, lo), Math.min(24000, hi)];
  }

  /** A two-line legend in the top-left corner, where the plot is usually empty. */
  function legend(ctx, box, series) {
    ctx.font = '10px ui-monospace, monospace';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left';
    series.forEach(function (item, index) {
      const y = PAD.top + 6 + index * 11;
      ctx.strokeStyle = item.color || SERIES_COLORS[index % SERIES_COLORS.length];
      ctx.lineWidth = 2;
      ctx.setLineDash(item.dash || []);
      ctx.beginPath();
      ctx.moveTo(PAD.left + 4, y);
      ctx.lineTo(PAD.left + 18, y);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = COLORS.text;
      ctx.fillText(String(item.name || ''), PAD.left + 22, y);
    });
  }

  function caption(ctx, box, text) {
    if (!text) return;
    ctx.fillStyle = COLORS.text;
    ctx.font = '10px ui-monospace, monospace';
    ctx.textAlign = 'left';
    ctx.fillText(text, PAD.left + 4, PAD.top + 6);
  }

  function note(ctx, box, text) {
    ctx.fillStyle = COLORS.text;
    ctx.font = '12px ui-monospace, monospace';
    ctx.textAlign = 'center';
    ctx.fillText(text, box.width / 2, box.height / 2);
  }

  const plots = {
    COLORS: COLORS,
    PAD: PAD,
    SERIES_COLORS: SERIES_COLORS,
    SERIES_DASHES: SERIES_DASHES,
    bandOf: bandOf,
    curves: curves,
    dbBounds: dbBounds,
    dbStep: dbStep,
    impulse: impulse,
    legend: legend,
    logTicks: logTicks,
    magnitude: magnitude,
    niceStep: niceStep,
    tickLabel: tickLabel,
    xForLog: xForLog,
    xForMs: xForMs,
    yForDb: yForDb
  };

  global.minirew = Object.assign(global.minirew || {}, { plot: plots });
  if (typeof module !== 'undefined' && module.exports) module.exports = plots;
})(typeof globalThis !== 'undefined' ? globalThis : this);
