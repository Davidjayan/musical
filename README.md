# Musical

Upload an audio or video file and get back two things:

1. **A printable sheet-music PDF** — a real engraved grand staff with detected
   key signature, time signature, tempo mark and hands split across treble and
   bass clefs.
2. **A play-along keyboard in the browser** — a five-octave (C2–C7) keyboard
   that lights up the keys as the recording plays, with falling notes above it
   and a speed control for practising slowly.

MIDI and MusicXML exports come along for free, so you can open the result in
MuseScore, Logic, or anything else and fix it up by ear.

## Setup

Requires Python 3.10+ and `ffmpeg` on PATH.

```bash
./setup.sh     # creates venv/ and installs dependencies
./run.sh       # serves on http://127.0.0.1:5000
```

Set `PORT` or `HOST` to change where it listens.

## How it works

```
upload ──► ffmpeg ──► basic-pitch ──► quantise ──► music21 ──► verovio ──► PDF
              │           │              │                        │
              │           │              └── beat grid, chords,   └── SVG pages
              │           │                  hand split               for the viewer
              │           └── raw note events ──────────────► keyboard + note roll
              └── browser-playable audio/video ─────────────► the player
```

| Stage | What does it |
| --- | --- |
| Media handling | `ffmpeg` — extracts a mono analysis WAV, and transcodes to MP4/M4A if the browser can't play the original |
| Note detection | [basic-pitch](https://github.com/spotify/basic-pitch), Spotify's polyphonic transcription model, run through `onnxruntime` |
| Tempo | `librosa` beat tracking, folded into a 70–180 BPM range |
| Notation | `music21` — quantising, key analysis, measures, clefs |
| Engraving | [Verovio](https://www.verovio.org/) → SVG → `cairosvg` → `pypdf` |

Two things are worth knowing about the design:

**The keyboard and the sheet come from different data.** The keyboard is driven
by raw, unquantised note times so it stays glued to the recording. The sheet is
built from a quantised, beat-aligned copy — a score that followed the
performance exactly would be unreadable.

**Each staff is collapsed into block chords.** Raw detections start and stop
independently, which a notation engine must render as several simultaneous
voices — for machine-detected music that comes out as a thicket of fragmented
rests. Since the inner voicing is guesswork anyway, notes sharing an onset
become one chord that ends at the next onset. It reads like piano music.

## Transcription settings

| Setting | Use it when |
| --- | --- |
| **Detection sensitivity** | Drop to *Low* when the score is cluttered with stray notes; raise to *High* for quiet or sparse playing |
| **What to transcribe** | *Melody only* reduces everything to a single line — much easier to read and to learn |
| **Rhythm detail** | Coarser grids give simpler, more playable rhythms |
| **Tempo** | Override when the detected BPM is a half or double of the real one |
| **Shortest note** | Raise to filter out blips, fret noise and re-triggered decays |

## Accuracy, honestly

Automatic transcription is an estimate. Clean solo piano works well; dense
mixes, drums and heavy distortion do not. Expect these:

- Loud notes excite harmonics that read as phantom notes an octave away, and
  thick chords produce difference tones below the real bass. Both are filtered
  when they're clearly weaker than the note that caused them, but not always.
- A decaying note can be re-detected as a repeated attack. *Shortest note*
  helps.
- Beat trackers lock onto half or double time. If the note values all look
  twice as long as they should, set the tempo manually.

The PDF is a starting point to edit, not a finished edition.

## Playing along

| Key | Action |
| --- | --- |
| `Space` | Play / pause |
| `←` `→` | Seek 5 seconds (hold `Shift` for 1) |

Speed runs from 0.25× to 2×, pitch-corrected so the music stays in its
original key. Notes above C7 or below C2 are folded into the nearest octave so
they still appear on the keyboard; the legend says when that happened.

## Layout

```
app.py                  Flask routes, upload validation, artefact serving
transcribe/
  audio.py              ffmpeg probing, analysis WAV, playback transcoding
  pitch.py              basic-pitch inference, artefact filtering, tempo
  score.py              quantising, chord collapsing, MIDI + MusicXML
  sheet.py              verovio engraving, SVG → PDF
  fonts.py              makes verovio's music font visible to cairo
  jobs.py               background job queue and the pipeline itself
static/js/keyboard.js   keyboard geometry, key highlighting, note roll canvas
static/js/app.js        upload, polling, transport, playback sync
```

Jobs run in a thread pool and are kept for 6 hours
(`MUSICAL_RETENTION_HOURS`). Uploads are deleted as soon as processing
finishes.

| Variable | Default | Notes |
| --- | --- | --- |
| `MUSICAL_MAX_UPLOAD_MB` | `400` | Rejected by Flask before the body is read |
| `MUSICAL_MAX_DURATION_MIN` | `20` | See below — this is the one that bounds memory |
| `MUSICAL_RETENTION_HOURS` | `6` | How long finished jobs and their files survive |
| `MUSICAL_TURNSTILE_SITE_KEY` | — | Cloudflare Turnstile public key |
| `MUSICAL_TURNSTILE_SECRET` | — | Unset disables the challenge entirely |
| `MUSICAL_CLEANUP_HOUR` / `_MINUTE` | `3` / `0` | Nightly clear-out, local server time |
| `MUSICAL_RATE_LIMIT` | `10` | Transcriptions per client per window; `0` disables |
| `MUSICAL_RATE_WINDOW_MIN` | `10` | Length of that window |
| `MUSICAL_TRUST_PROXY` | off | Read client IP from `X-Forwarded-For` |
| `HOST` / `PORT` | `127.0.0.1` / `5000` | |

## Rate limiting

Starting a transcription is capped per client — 10 per 10 minutes by default.
The window slides rather than resetting on a fixed boundary, so the limit
can't be doubled by straddling one: ten requests at 09:59 followed by ten more
at 10:00 would both fit inside a fixed bucket. Over-limit requests get a 429
with a `Retry-After` header and a message saying how long to wait.

Clients are identified by IP, so **`MUSICAL_TRUST_PROXY` must be on behind
nginx** — otherwise every visitor arrives as `127.0.0.1` and shares one
budget. The app logs a warning at startup if limiting is on and the proxy
setting is not.

`deploy/nginx-ratelimit.conf` adds a second, looser limit at the edge. It
exists because nginx can turn a request away before receiving its body, so a
flood of large uploads costs no bandwidth. The app's limit is the one that
should normally turn people away; nginx is the blunt backstop.

## Bot protection

Uploads can be gated behind [Cloudflare Turnstile](https://developers.cloudflare.com/turnstile/).
Set both keys and the widget appears on the form; the token is verified server
side before a file is written or any work is queued. Leave
`MUSICAL_TURNSTILE_SECRET` unset and the check is skipped, which is what local
development wants — the app logs a warning at startup so a misconfigured
production box is obvious.

Verification **fails closed**: if Cloudflare can't be reached the upload is
refused, because failing open would make the challenge trivial to bypass by
blocking the callback.

Tokens are single-use, so the widget is reset after every submission — without
that, a second transcription in the same page load would be rejected as a
duplicate.

## Nightly clean-out

A daemon thread inside the app clears generated files once a day at
`MUSICAL_CLEANUP_HOUR`. It walks the filesystem rather than the in-memory job
table, so it also reclaims directories orphaned by a restart, which the
per-upload purge cannot see. Directories belonging to a queued or running job
are never touched, and staging folders are only removed once they are six
hours old, so an upload in flight is never pulled out from under itself.

This is deliberately in-process rather than a cron entry: a separate process
has no idea which jobs are still live and would happily delete files
mid-transcription.

## Hosting

Measured on an 8-core machine:

| | |
| --- | --- |
| Idle after model load | 200 MB |
| Steady state after many jobs | 640 MB, flat — no leak |
| Two concurrent 10-minute jobs | 950 MB peak |
| Throughput | ~8× faster than realtime, saturating 2–3 cores |
| Disk | ~840 MB for the virtualenv |

Peak memory tracks the **length of the recording**, at roughly 75 MB per
minute, so `MUSICAL_MAX_DURATION_MIN` is what actually bounds a job — the
upload size cap does not, because a 400 MB MP3 is several hours of audio.
Budget `640 MB + 75 MB × your duration limit`. The default of 20 minutes fits
a 4 GB server with room to spare.

Concurrency does not multiply that figure: note detection is serialised by a
lock, so two jobs cannot both be in the memory-hungry stage at once.

**Run a single worker process.** Job state lives in memory, so with
`gunicorn -w 2` a status poll can land on the worker that doesn't own the job
and 404s. Scale with threads instead — `deploy/start-production.sh` does this
and is what pm2 runs.

Ready-made deployment files:

| File | Purpose |
| --- | --- |
| `deploy/musical.env.example` | Copy to `.env`, fill in, `chmod 600` |
| `deploy/start-production.sh` | Loads `.env`, execs gunicorn on one worker |
| `deploy/ecosystem.config.js` | pm2 process definition |
| `deploy/nginx-musical.conf` | Reverse proxy — note `client_max_body_size` |

The two settings most likely to bite: nginx's default 1 MB body limit rejects
every real upload with a 413, and Cloudflare's proxy caps request bodies at
100 MB on free and Pro plans regardless of what nginx allows.
