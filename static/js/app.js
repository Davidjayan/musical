/* Upload -> poll -> play. Drives the keyboard and roll off the media clock. */
(function () {
  'use strict';

  var STAGES = [
    { key: 'upload',  label: 'Reading media' },
    { key: 'audio',   label: 'Preparing audio' },
    { key: 'detect',  label: 'Detecting notes' },
    { key: 'rhythm',  label: 'Finding tempo and rhythm' },
    { key: 'engrave', label: 'Engraving sheet music' },
    { key: 'done',    label: 'Complete' }
  ];

  var POLL_INTERVAL = 900;

  var $ = function (id) { return document.getElementById(id); };

  var state = {
    file: null,
    jobId: null,
    pollTimer: null,
    result: null,
    media: null,
    notes: [],
    maxNoteLength: 2,
    keyboard: null,
    roll: null,
    rafId: null,
    page: 0,
    lastHighlightKey: ''
  };

  // ------------------------------------------------------------------ utils

  function formatTime(seconds) {
    if (!isFinite(seconds) || seconds < 0) { seconds = 0; }
    var m = Math.floor(seconds / 60);
    var s = Math.floor(seconds % 60);
    return m + ':' + (s < 10 ? '0' : '') + s;
  }

  function formatBytes(bytes) {
    if (bytes < 1024) { return bytes + ' B'; }
    var units = ['KB', 'MB', 'GB'];
    var value = bytes / 1024;
    var i = 0;
    while (value >= 1024 && i < units.length - 1) { value /= 1024; i++; }
    return value.toFixed(value < 10 ? 1 : 0) + ' ' + units[i];
  }

  function show(el) { el.hidden = false; }
  function hide(el) { el.hidden = true; }

  // ----------------------------------------------------------------- upload

  function setFile(file) {
    state.file = file || null;
    var chosen = $('chosen-file');
    if (!file) {
      hide(chosen);
      $('submit-btn').disabled = true;
      $('file-input').value = '';
      return;
    }
    $('chosen-name').textContent = file.name;
    $('chosen-size').textContent = formatBytes(file.size);
    show(chosen);
    $('submit-btn').disabled = false;
    hide($('form-error'));

    if (!$('opt-title').value) {
      $('opt-title').placeholder = file.name.replace(/\.[^.]+$/, '');
    }
  }

  function wireUpload() {
    var dropzone = $('dropzone');
    var input = $('file-input');

    dropzone.addEventListener('click', function () { input.click(); });
    dropzone.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); input.click(); }
    });

    input.addEventListener('change', function () {
      setFile(input.files && input.files[0]);
    });

    ['dragenter', 'dragover'].forEach(function (type) {
      dropzone.addEventListener(type, function (e) {
        e.preventDefault();
        dropzone.classList.add('is-dragging');
      });
    });
    ['dragleave', 'drop'].forEach(function (type) {
      dropzone.addEventListener(type, function (e) {
        e.preventDefault();
        if (type === 'dragleave' && dropzone.contains(e.relatedTarget)) { return; }
        dropzone.classList.remove('is-dragging');
      });
    });
    dropzone.addEventListener('drop', function (e) {
      if (e.dataTransfer && e.dataTransfer.files.length) {
        setFile(e.dataTransfer.files[0]);
      }
    });

    $('clear-file').addEventListener('click', function (e) {
      e.stopPropagation();
      setFile(null);
    });

    $('opt-minlen').addEventListener('input', function () {
      $('opt-minlen-value').textContent = this.value + ' ms';
    });

    $('upload-form').addEventListener('submit', submitJob);
    $('error-retry').addEventListener('click', resetToUpload);
    $('restart-btn').addEventListener('click', resetToUpload);
  }

  /* Turnstile tokens are single-use, so one must be issued per upload. The
   * widget is only on the page when a site key is configured. */
  function turnstileToken() {
    var field = document.querySelector('[name="cf-turnstile-response"]');
    return field ? field.value : null;
  }

  function resetTurnstile() {
    if (window.turnstile && typeof window.turnstile.reset === 'function') {
      try { window.turnstile.reset(); } catch (e) { /* widget not rendered yet */ }
    }
  }

  function submitJob(event) {
    event.preventDefault();
    if (!state.file) { return; }

    var data = new FormData();
    data.append('file', state.file);
    var token = turnstileToken();
    if (token !== null) { data.append('cf-turnstile-response', token); }
    data.append('title', $('opt-title').value);
    data.append('sensitivity', $('opt-sensitivity').value);
    data.append('melody_only', $('opt-melody').value);
    data.append('grid', $('opt-grid').value);
    data.append('tempo_override', $('opt-tempo').value);
    data.append('min_note_ms', $('opt-minlen').value);

    $('submit-btn').disabled = true;
    $('submit-btn').textContent = 'Uploading…';

    fetch('/api/transcribe', { method: 'POST', body: data })
      .then(function (res) {
        return res.json().then(function (body) {
          if (!res.ok) { throw new Error(body.error || 'Upload failed.'); }
          return body;
        });
      })
      .then(function (job) {
        state.jobId = job.id;
        // The token this upload used is now spent; arm a fresh one in case the
        // visitor transcribes again without reloading.
        resetTurnstile();
        hide($('upload-panel'));
        show($('progress-panel'));
        $('progress-file').textContent = state.file.name;
        renderStages('upload');
        poll();
      })
      .catch(function (err) {
        resetTurnstile();
        $('submit-btn').disabled = false;
        $('submit-btn').textContent = 'Transcribe';
        var box = $('form-error');
        box.textContent = err.message;
        show(box);
      });
  }

  // ---------------------------------------------------------------- polling

  function renderStages(currentKey) {
    var list = $('stage-list');
    var currentIndex = STAGES.findIndex(function (s) { return s.key === currentKey; });
    list.innerHTML = '';
    STAGES.forEach(function (stage, i) {
      if (stage.key === 'done') { return; }
      var li = document.createElement('li');
      li.textContent = stage.label;
      if (i < currentIndex || currentKey === 'done') { li.className = 'stage-done'; }
      else if (i === currentIndex) { li.className = 'stage-active'; }
      list.appendChild(li);
    });
  }

  function poll() {
    fetch('/api/jobs/' + state.jobId)
      .then(function (res) {
        return res.json().then(function (body) {
          if (!res.ok) { throw new Error(body.error || 'Lost track of that job.'); }
          return body;
        });
      })
      .then(function (job) {
        $('progress-fill').style.width = job.progress + '%';
        $('progress-track').setAttribute('aria-valuenow', String(job.progress));
        $('progress-title').textContent = job.message || 'Transcribing…';
        renderStages(job.stage);

        if (job.status === 'done') {
          showResult(job.result);
        } else if (job.status === 'error') {
          showError(job.error || 'Transcription failed.');
        } else {
          state.pollTimer = setTimeout(poll, POLL_INTERVAL);
        }
      })
      .catch(function (err) { showError(err.message); });
  }

  function showError(message) {
    clearTimeout(state.pollTimer);
    hide($('progress-panel'));
    hide($('result-panel'));
    $('error-message').textContent = message;
    show($('error-panel'));
    show($('restart-btn'));
  }

  function resetToUpload() {
    clearTimeout(state.pollTimer);
    stopLoop();
    if (state.media) { state.media.pause(); }
    state.media = null;
    state.result = null;
    state.jobId = null;
    $('media-wrap').innerHTML = '';
    hide($('result-panel'));
    hide($('error-panel'));
    hide($('progress-panel'));
    hide($('restart-btn'));
    show($('upload-panel'));
    $('submit-btn').disabled = !state.file;
    $('submit-btn').textContent = 'Transcribe';
  }

  // ----------------------------------------------------------------- result

  function showResult(result) {
    state.result = result;
    state.notes = result.notes.slice().sort(function (a, b) { return a.start - b.start; });
    state.maxNoteLength = state.notes.reduce(function (max, n) {
      return Math.max(max, n.end - n.start);
    }, 1) + 0.5;

    hide($('progress-panel'));
    show($('result-panel'));
    show($('restart-btn'));

    $('result-title').textContent = result.title;
    renderFacts(result);

    $('download-pdf').href = result.pdfUrl;
    $('download-midi').href = result.midiUrl;
    $('download-xml').href = result.musicxmlUrl;

    buildMedia(result);
    buildKeyboard(result);
    buildSheet(result);
  }

  function renderFacts(result) {
    var stats = result.stats || {};
    var facts = [
      ['Tempo', Math.round(result.tempo) + ' BPM' + (result.tempoOverridden ? ' (set)' : '')],
      ['Key', result.key || 'undetermined'],
      ['Measures', result.measures != null ? result.measures : '—'],
      ['Notes', stats.noteCount != null ? stats.noteCount : '—'],
      ['Range', stats.lowestPitch != null
        ? window.PianoView.noteName(stats.lowestPitch) + ' – ' + window.PianoView.noteName(stats.highestPitch)
        : '—'],
      ['Pages', stats.pages != null ? stats.pages : '—']
    ];

    var dl = $('result-facts');
    dl.innerHTML = '';
    facts.forEach(function (pair) {
      var cell = document.createElement('div');
      cell.className = 'fact';
      var dt = document.createElement('dt');
      dt.textContent = pair[0];
      var dd = document.createElement('dd');
      dd.textContent = pair[1];
      cell.appendChild(dt);
      cell.appendChild(dd);
      dl.appendChild(cell);
    });
  }

  // ------------------------------------------------------------------ media

  function buildMedia(result) {
    var wrap = $('media-wrap');
    wrap.innerHTML = '';
    wrap.classList.toggle('is-audio', result.mediaKind !== 'video');

    var media = document.createElement(result.mediaKind === 'video' ? 'video' : 'audio');
    media.src = result.mediaUrl;
    media.preload = 'auto';
    media.playsInline = true;
    if (result.mediaKind === 'video') {
      media.className = 'media-video';
    } else {
      media.className = 'media-audio';
      var art = document.createElement('div');
      art.className = 'audio-art';
      art.innerHTML = '<span aria-hidden="true">♫</span><p>' + escapeHtml(result.title) + '</p>';
      wrap.appendChild(art);
    }
    wrap.appendChild(media);
    state.media = media;

    media.addEventListener('loadedmetadata', function () {
      $('time-total').textContent = formatTime(media.duration);
    });
    media.addEventListener('play', function () {
      setPlayIcon(true);
      startLoop();
    });
    media.addEventListener('pause', function () {
      setPlayIcon(false);
      stopLoop();
      tick(); // settle the display on the exact paused frame
    });
    media.addEventListener('ended', function () {
      setPlayIcon(false);
      stopLoop();
      state.keyboard.clear();
    });
    media.addEventListener('seeking', function () { tick(); });

    wireTransport();
  }

  function escapeHtml(text) {
    var div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
  }

  function setPlayIcon(playing) {
    $('play-btn').querySelector('.icon-play').hidden = playing;
    $('play-btn').querySelector('.icon-pause').hidden = !playing;
    $('play-btn').setAttribute('aria-label', playing ? 'Pause' : 'Play');
  }

  function wireTransport() {
    var seek = $('seek');
    var scrubbing = false;

    $('play-btn').onclick = togglePlay;

    // Assigned as properties, not listeners: this runs again for every new
    // transcription, and addEventListener would stack up duplicates.
    seek.oninput = function () {
      scrubbing = true;
      var duration = state.media.duration || 0;
      $('time-current').textContent = formatTime(duration * (seek.value / 1000));
    };
    seek.onchange = function () {
      var duration = state.media.duration || 0;
      state.media.currentTime = duration * (seek.value / 1000);
      scrubbing = false;
      tick();
    };
    state.seekIsScrubbing = function () { return scrubbing; };

    var slider = $('speed-slider');
    slider.oninput = function () { applySpeed(slider.value / 100); };

    Array.prototype.forEach.call($('speed-presets').children, function (btn) {
      btn.onclick = function () { applySpeed(parseFloat(btn.dataset.speed)); };
    });

    applySpeed(1);
  }

  function applySpeed(rate) {
    rate = Math.min(2, Math.max(0.25, rate));
    if (state.media) {
      state.media.playbackRate = rate;
      // Keep the music in its original key while slowed down for practice.
      state.media.preservesPitch = true;
      state.media.mozPreservesPitch = true;
      state.media.webkitPreservesPitch = true;
    }
    $('speed-slider').value = Math.round(rate * 100);
    $('speed-value').textContent = rate.toFixed(2) + '×';
    Array.prototype.forEach.call($('speed-presets').children, function (btn) {
      btn.classList.toggle('active', Math.abs(parseFloat(btn.dataset.speed) - rate) < 0.001);
    });
  }

  function togglePlay() {
    if (!state.media) { return; }
    if (state.media.paused) {
      state.media.play().catch(function () { /* user gesture required */ });
    } else {
      state.media.pause();
    }
  }

  // -------------------------------------------------------------- keyboard

  function buildKeyboard(result) {
    if (!state.keyboard) {
      state.keyboard = new window.PianoView.Keyboard($('keyboard'));
      state.roll = new window.PianoView.NoteRoll($('roll'));

      $('toggle-labels').addEventListener('change', function () {
        state.keyboard.setLabels(this.checked);
      });
      $('toggle-hands').addEventListener('change', function () {
        state.keyboard.setColourByHand(this.checked);
        state.roll.setColourByHand(this.checked);
        tick();
      });
      $('toggle-roll').addEventListener('change', function () {
        state.roll.setEnabled(this.checked);
        tick();
      });
      window.addEventListener('resize', function () {
        state.roll.resize();
        tick();
      });
    }

    state.keyboard.setSplit(result.splitPitch);
    state.keyboard.setLabels($('toggle-labels').checked);
    state.keyboard.setColourByHand($('toggle-hands').checked);
    state.keyboard.clear();

    state.roll.setSplit(result.splitPitch);
    state.roll.setColourByHand($('toggle-hands').checked);
    state.roll.setNotes(state.notes);
    state.roll.setEnabled($('toggle-roll').checked);

    // The canvas has no size until its panel is visible.
    requestAnimationFrame(function () { state.roll.resize(); tick(); });

    var low = result.stats.lowestPitch;
    var high = result.stats.highestPitch;
    var outside = state.notes.filter(function (n) {
      return n.pitch < window.PianoView.LOW_MIDI || n.pitch > window.PianoView.HIGH_MIDI;
    }).length;

    var text = 'Keyboard spans C2–C7 · piece spans ' +
      window.PianoView.noteName(low) + '–' + window.PianoView.noteName(high);
    if (outside > 0) {
      text += ' · ' + outside + ' note' + (outside === 1 ? '' : 's') +
        ' outside the range, shown folded into the nearest octave';
    }
    $('legend-range').textContent = text;
  }

  /** Pitches sounding at time t, folded onto the visible keyboard. */
  function activeAt(t) {
    var out = {};
    var split = state.result ? state.result.splitPitch : 60;
    var notes = state.notes;

    // Notes are ordered by onset, so nothing starting before (t - longest note)
    // can still be sounding. Binary-search that bound and scan forward.
    var lo = lowerBound(notes, t - state.maxNoteLength);
    for (var i = lo; i < notes.length; i++) {
      var note = notes[i];
      if (note.start > t) { break; }
      if (note.end > t) {
        out[window.PianoView.fold(note.pitch)] = note.pitch >= split ? 'right' : 'left';
      }
    }
    return out;
  }

  function lowerBound(notes, time) {
    var lo = 0;
    var hi = notes.length;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (notes[mid].start < time) { lo = mid + 1; } else { hi = mid; }
    }
    return lo;
  }

  function tick() {
    if (!state.media || !state.keyboard) { return; }
    var t = state.media.currentTime || 0;

    var pitches = activeAt(t);
    var signature = Object.keys(pitches).sort().join(',');
    if (signature !== state.lastHighlightKey) {
      state.keyboard.highlight(pitches);
      state.lastHighlightKey = signature;
    }

    if (state.roll) { state.roll.draw(t); }

    var duration = state.media.duration || 0;
    if (duration && !(state.seekIsScrubbing && state.seekIsScrubbing())) {
      $('seek').value = String(Math.round((t / duration) * 1000));
      $('time-current').textContent = formatTime(t);
    }
  }

  function startLoop() {
    stopLoop();
    var loop = function () {
      tick();
      state.rafId = requestAnimationFrame(loop);
    };
    state.rafId = requestAnimationFrame(loop);
  }

  function stopLoop() {
    if (state.rafId) { cancelAnimationFrame(state.rafId); state.rafId = null; }
  }

  // ------------------------------------------------------------------ sheet

  function buildSheet(result) {
    var viewer = $('sheet-viewer');
    viewer.innerHTML = '';
    state.page = 0;

    result.svgPages.forEach(function (url, index) {
      var page = document.createElement('div');
      page.className = 'sheet-page';
      page.hidden = index !== 0;
      var img = document.createElement('img');
      img.src = url;
      img.alt = 'Sheet music page ' + (index + 1);
      img.loading = index === 0 ? 'eager' : 'lazy';
      page.appendChild(img);
      viewer.appendChild(page);
    });

    var nav = $('sheet-nav');
    nav.hidden = result.svgPages.length < 2;
    $('page-prev').onclick = function () { turnPage(-1); };
    $('page-next').onclick = function () { turnPage(1); };
    updatePageIndicator();
  }

  function turnPage(delta) {
    var pages = $('sheet-viewer').children;
    var next = Math.min(pages.length - 1, Math.max(0, state.page + delta));
    if (next === state.page) { return; }
    pages[state.page].hidden = true;
    pages[next].hidden = false;
    state.page = next;
    updatePageIndicator();
  }

  function updatePageIndicator() {
    var total = $('sheet-viewer').children.length;
    $('page-indicator').textContent = 'Page ' + (state.page + 1) + ' of ' + total;
    $('page-prev').disabled = state.page === 0;
    $('page-next').disabled = state.page >= total - 1;
  }

  // -------------------------------------------------------------- shortcuts

  function wireShortcuts() {
    document.addEventListener('keydown', function (e) {
      if (!state.media) { return; }
      var tag = (e.target.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select') { return; }

      if (e.code === 'Space') {
        e.preventDefault();
        togglePlay();
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        state.media.currentTime = Math.max(0, state.media.currentTime - (e.shiftKey ? 1 : 5));
        tick();
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        state.media.currentTime = Math.min(state.media.duration || 0,
          state.media.currentTime + (e.shiftKey ? 1 : 5));
        tick();
      }
    });
  }

  wireUpload();
  wireShortcuts();
}());
