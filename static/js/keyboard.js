/* 5-octave keyboard (C2–C7) plus the falling-note roll above it.
 *
 * Both views share one geometry table so a note's column in the roll lines up
 * exactly with the key it lands on. Positions are stored as fractions of the
 * full width, which keeps everything responsive without recomputing on resize.
 */
(function (global) {
  'use strict';

  var LOW_MIDI = 36;   // C2
  var HIGH_MIDI = 96;  // C7 — 61 keys, five full octaves
  var NAMES = ['C', 'C♯', 'D', 'D♯', 'E', 'F', 'F♯', 'G', 'G♯', 'A', 'A♯', 'B'];
  var BLACK_CLASSES = [1, 3, 6, 8, 10];

  function isBlack(midi) {
    return BLACK_CLASSES.indexOf(((midi % 12) + 12) % 12) !== -1;
  }

  function noteName(midi) {
    return NAMES[((midi % 12) + 12) % 12] + (Math.floor(midi / 12) - 1);
  }

  /** Bring an out-of-range pitch onto the visible keyboard by whole octaves. */
  function fold(midi) {
    while (midi < LOW_MIDI) { midi += 12; }
    while (midi > HIGH_MIDI) { midi -= 12; }
    return midi;
  }

  /** Fractional x/width for every key, in one pass over the range. */
  function buildGeometry() {
    var whiteTotal = 0;
    var m;
    for (m = LOW_MIDI; m <= HIGH_MIDI; m++) {
      if (!isBlack(m)) { whiteTotal++; }
    }

    var whiteWidth = 1 / whiteTotal;
    var blackWidth = whiteWidth * 0.62;
    var keys = {};
    var order = [];
    var whiteIndex = 0;

    for (m = LOW_MIDI; m <= HIGH_MIDI; m++) {
      var black = isBlack(m);
      var entry;
      if (black) {
        // Straddle the boundary between the white key just passed and the next.
        entry = { midi: m, black: true, x: whiteIndex * whiteWidth - blackWidth / 2, w: blackWidth };
      } else {
        entry = { midi: m, black: false, x: whiteIndex * whiteWidth, w: whiteWidth };
        whiteIndex++;
      }
      entry.name = noteName(m);
      keys[m] = entry;
      order.push(entry);
    }

    return { keys: keys, order: order, whiteTotal: whiteTotal, whiteWidth: whiteWidth };
  }

  var GEOMETRY = buildGeometry();

  // ---------------------------------------------------------------- Keyboard

  function Keyboard(container) {
    this.el = container;
    this.elements = {};
    this.active = {};
    this.showLabels = false;
    this.colourByHand = true;
    this.splitPitch = 60;
    this.render();
  }

  Keyboard.prototype.render = function () {
    this.el.innerHTML = '';
    var whites = document.createDocumentFragment();
    var blacks = document.createDocumentFragment();

    GEOMETRY.order.forEach(function (key) {
      var el = document.createElement('div');
      el.className = 'key ' + (key.black ? 'key-black' : 'key-white');
      el.style.left = (key.x * 100) + '%';
      el.style.width = (key.w * 100) + '%';
      el.dataset.midi = String(key.midi);

      var label = document.createElement('span');
      label.className = 'key-label';
      label.textContent = key.name;
      el.appendChild(label);

      // Octave C's stay labelled even when note names are off — they are how
      // you find your place on a keyboard this wide.
      if (!key.black && key.midi % 12 === 0) {
        var anchor = document.createElement('span');
        anchor.className = 'key-anchor';
        anchor.textContent = key.name;
        el.appendChild(anchor);
        el.classList.add('key-c');
      }

      (key.black ? blacks : whites).appendChild(el);
      this.elements[key.midi] = el;
    }, this);

    // Black keys must paint over white ones, so they go in last.
    this.el.appendChild(whites);
    this.el.appendChild(blacks);
  };

  Keyboard.prototype.setLabels = function (on) {
    this.showLabels = on;
    this.el.classList.toggle('show-labels', on);
  };

  Keyboard.prototype.setColourByHand = function (on) {
    this.colourByHand = on;
    this.el.classList.toggle('mono-hands', !on);
  };

  Keyboard.prototype.setSplit = function (pitch) {
    this.splitPitch = pitch;
  };

  /** `pitches` is a map of foldedMidi -> 'left' | 'right'. */
  Keyboard.prototype.highlight = function (pitches) {
    var midi;
    for (midi in this.active) {
      if (!(midi in pitches)) {
        var stale = this.elements[midi];
        if (stale) { stale.classList.remove('is-on', 'hand-left', 'hand-right'); }
      }
    }
    for (midi in pitches) {
      var el = this.elements[midi];
      if (!el) { continue; }
      if (!(midi in this.active)) {
        el.classList.add('is-on');
      }
      el.classList.toggle('hand-right', pitches[midi] === 'right');
      el.classList.toggle('hand-left', pitches[midi] === 'left');
    }
    this.active = pitches;
  };

  Keyboard.prototype.clear = function () {
    this.highlight({});
  };

  // ---------------------------------------------------------------- NoteRoll

  function NoteRoll(canvas, options) {
    options = options || {};
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.notes = [];
    this.lookAhead = options.lookAhead || 3.0;
    this.splitPitch = 60;
    this.colourByHand = true;
    this.enabled = true;
    this.dpr = 1;
    this.cursor = 0;
    this.resize();
  }

  NoteRoll.prototype.setNotes = function (notes) {
    // Sorted by start so the draw loop can walk a moving window.
    this.notes = notes.slice().sort(function (a, b) { return a.start - b.start; });
    this.cursor = 0;
  };

  NoteRoll.prototype.setSplit = function (pitch) { this.splitPitch = pitch; };
  NoteRoll.prototype.setColourByHand = function (on) { this.colourByHand = on; };

  NoteRoll.prototype.setEnabled = function (on) {
    this.enabled = on;
    this.canvas.parentNode.hidden = !on;
    if (on) { this.resize(); }
  };

  NoteRoll.prototype.resize = function () {
    var rect = this.canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) { return; }
    this.dpr = global.devicePixelRatio || 1;
    this.canvas.width = Math.round(rect.width * this.dpr);
    this.canvas.height = Math.round(rect.height * this.dpr);
    this.width = rect.width;
    this.height = rect.height;
  };

  NoteRoll.prototype.draw = function (now) {
    if (!this.enabled || !this.width) { return; }

    var ctx = this.ctx;
    var w = this.width;
    var h = this.height;

    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    this.drawGuides(ctx, w, h);

    var span = this.lookAhead;
    var windowEnd = now + span;
    var i;

    // Rewind the cursor after a seek, then advance past notes already gone.
    if (this.cursor > 0 && this.notes[this.cursor - 1] &&
        this.notes[this.cursor - 1].end > now) {
      this.cursor = 0;
    }
    while (this.cursor < this.notes.length && this.notes[this.cursor].end < now - 0.15) {
      this.cursor++;
    }

    for (i = this.cursor; i < this.notes.length; i++) {
      var note = this.notes[i];
      if (note.start > windowEnd) { break; }

      var key = GEOMETRY.keys[fold(note.pitch)];
      if (!key) { continue; }

      var yStart = h * (1 - (note.start - now) / span);
      var yEnd = h * (1 - (note.end - now) / span);
      var top = Math.max(-4, yEnd);
      var bottom = Math.min(h, yStart);
      if (bottom <= 0 || top >= h) { continue; }

      var barHeight = Math.max(4, bottom - top);
      var pad = key.black ? 1.5 : 2.5;
      var x = key.x * w + pad;
      var barWidth = Math.max(3, key.w * w - pad * 2);
      var live = note.start <= now && note.end > now;

      ctx.fillStyle = this.colourFor(note, live);
      this.roundRect(ctx, x, top, barWidth, barHeight, Math.min(4, barWidth / 2));
      ctx.fill();

      if (live) {
        ctx.save();
        ctx.globalAlpha = 0.55;
        ctx.shadowColor = this.colourFor(note, true);
        ctx.shadowBlur = 14;
        ctx.fill();
        ctx.restore();
      }
    }

    // The strike line: notes reach it exactly when they sound.
    ctx.fillStyle = 'rgba(255, 255, 255, 0.45)';
    ctx.fillRect(0, h - 1.5, w, 1.5);
  };

  /* Violet is the right hand, cyan the left - matching the lit keys and the
   * Daily Grace palette the rest of the page is built from. */
  NoteRoll.prototype.colourFor = function (note, live) {
    var right = live ? 'rgba(139, 92, 246, 0.98)' : 'rgba(124, 58, 237, 0.58)';
    if (!this.colourByHand || note.pitch >= this.splitPitch) { return right; }
    return live ? 'rgba(34, 197, 224, 0.98)' : 'rgba(8, 145, 178, 0.58)';
  };

  NoteRoll.prototype.drawGuides = function (ctx, w, h) {
    ctx.save();
    GEOMETRY.order.forEach(function (key) {
      if (key.black) { return; }
      if (key.midi % 12 === 0) {
        ctx.fillStyle = 'rgba(148, 163, 184, 0.16)';
        ctx.fillRect(key.x * w, 0, 1, h);
      } else if (key.midi % 12 === 5) {
        ctx.fillStyle = 'rgba(148, 163, 184, 0.07)';
        ctx.fillRect(key.x * w, 0, 1, h);
      }
    });
    ctx.restore();
  };

  NoteRoll.prototype.roundRect = function (ctx, x, y, w, h, r) {
    ctx.beginPath();
    if (ctx.roundRect) {
      ctx.roundRect(x, y, w, h, r);
    } else {
      ctx.moveTo(x + r, y);
      ctx.arcTo(x + w, y, x + w, y + h, r);
      ctx.arcTo(x + w, y + h, x, y + h, r);
      ctx.arcTo(x, y + h, x, y, r);
      ctx.arcTo(x, y, x + w, y, r);
      ctx.closePath();
    }
  };

  global.PianoView = {
    Keyboard: Keyboard,
    NoteRoll: NoteRoll,
    LOW_MIDI: LOW_MIDI,
    HIGH_MIDI: HIGH_MIDI,
    fold: fold,
    noteName: noteName,
    isBlack: isBlack
  };

}(window));
