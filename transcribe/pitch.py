"""Audio -> note events, using Spotify's basic-pitch (ONNX runtime)."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

_model_lock = threading.Lock()
_model = None

# basic-pitch's own graph is not thread-safe; serialise inference.
_infer_lock = threading.Lock()


@dataclass
class Note:
    start: float
    end: float
    pitch: int          # MIDI note number
    velocity: int       # 1-127
    confidence: float   # 0-1, basic-pitch amplitude

    def as_dict(self) -> dict:
        d = asdict(self)
        d["start"] = round(self.start, 4)
        d["end"] = round(self.end, 4)
        d["confidence"] = round(self.confidence, 3)
        return d


def _get_model():
    global _model
    with _model_lock:
        if _model is None:
            from basic_pitch import FilenameSuffix, build_icassp_2022_model_path
            from basic_pitch.inference import Model

            path = build_icassp_2022_model_path(FilenameSuffix.onnx)
            log.info("loading basic-pitch model from %s", path)
            _model = Model(str(path))
        return _model


def warm_up() -> None:
    """Load the model ahead of the first upload so that job isn't slow."""
    try:
        _get_model()
    except Exception:
        log.exception("model warm-up failed; will retry on first job")


def transcribe(
    wav_path: Path,
    *,
    onset_threshold: float = 0.5,
    frame_threshold: float = 0.3,
    minimum_note_length: float = 130.0,
    min_pitch: int | None = None,
    max_pitch: int | None = None,
    min_confidence: float = 0.0,
) -> list[Note]:
    """Run polyphonic note detection over an analysis WAV."""
    from basic_pitch.inference import predict

    def hz(midi: int | None):
        return None if midi is None else float(440.0 * 2 ** ((midi - 69) / 12.0))

    with _infer_lock:
        _, _, note_events = predict(
            str(wav_path),
            _get_model(),
            onset_threshold=onset_threshold,
            frame_threshold=frame_threshold,
            minimum_note_length=minimum_note_length,
            minimum_frequency=hz(min_pitch),
            maximum_frequency=hz(max_pitch),
            multiple_pitch_bends=False,
            melodia_trick=True,
        )

    notes: list[Note] = []
    for start, end, pitch, amplitude, _bends in note_events:
        if end <= start:
            continue
        amp = float(np.clip(amplitude, 0.0, 1.0))
        # Overtones of a strongly-played note come back as weak phantom notes
        # an octave up; a confidence floor is the cheapest way to drop them.
        if amp < min_confidence:
            continue
        notes.append(
            Note(
                start=float(start),
                end=float(end),
                pitch=int(pitch),
                velocity=int(np.clip(round(amp * 110) + 17, 1, 127)),
                confidence=amp,
            )
        )

    notes.sort(key=lambda n: (n.start, n.pitch))
    return notes


def suppress_octave_artifacts(
    notes: list[Note],
    *,
    onset_window: float = 0.06,
    upper_ratio: float = 0.55,
    lower_ratio: float = 0.42,
) -> list[Note]:
    """Drop phantom notes an octave from a much stronger simultaneous note.

    A loud note excites its own second harmonic hard enough that the detector
    reports it as a separate note twelve semitones up, and thick chords
    likewise produce spurious notes an octave down. Genuine octave doubling is
    common in real music, so a note is only removed when it is simultaneous
    with, and markedly weaker than, its neighbour an octave away. The floor is
    stricter downwards because real bass notes are quiet but load-bearing.
    """
    import bisect

    by_start = sorted(notes, key=lambda n: n.start)
    starts = [n.start for n in by_start]
    doomed: set[int] = set()

    for index, note in enumerate(by_start):
        lo = bisect.bisect_left(starts, note.start - onset_window)
        hi = bisect.bisect_right(starts, note.start + onset_window)
        for other in by_start[lo:hi]:
            if other.pitch == note.pitch - 12:
                ratio = upper_ratio     # `note` sits above a stronger partner
            elif other.pitch == note.pitch + 12:
                ratio = lower_ratio     # `note` sits below one
            else:
                continue
            if note.confidence < other.confidence * ratio:
                doomed.add(index)
                break

    return [n for i, n in enumerate(by_start) if i not in doomed]


def drop_range_outliers(
    notes: list[Note],
    *,
    confidence_ceiling: float = 0.60,
    margin: int = 12,
    max_share: float = 0.03,
) -> list[Note]:
    """Remove a handful of stray notes far outside the music's actual range.

    Thick chords generate difference tones that the detector hears as isolated
    notes well below anything really played; on the staff they show up as
    unreadable stacks of ledger lines. Genuine extremes of range recur and
    arrive with confidence, so a note is only dropped when it is more than an
    octave outside the bulk of the material, weakly detected, *and* part of a
    tiny minority - if the outliers are numerous they are the piece, not noise.
    """
    if len(notes) < 20:
        return notes

    pitches = sorted(n.pitch for n in notes)
    low_band = pitches[int(len(pitches) * 0.05)]
    high_band = pitches[int(len(pitches) * 0.95)]

    suspects = {
        id(n) for n in notes
        if (n.pitch < low_band - margin or n.pitch > high_band + margin)
        and n.confidence < confidence_ceiling
    }

    if not suspects or len(suspects) > len(notes) * max_share:
        return notes

    return [n for n in notes if id(n) not in suspects]


def keep_melody(notes: list[Note], min_length: float = 0.06) -> list[Note]:
    """Reduce a polyphonic transcription to a single top-voice line.

    Walks notes in onset order keeping one voice. The melody is usually the
    top line, but a weak overtone also sits above its fundamental -- so a
    clearly stronger note wins outright, and pitch only breaks near-ties.
    """
    def outranks(candidate: Note, incumbent: Note) -> bool:
        if candidate.confidence > incumbent.confidence + 0.12:
            return True
        if incumbent.confidence > candidate.confidence + 0.12:
            return False
        return candidate.pitch > incumbent.pitch

    kept: list[Note] = []
    for note in sorted(notes, key=lambda n: (n.start, -n.pitch)):
        if not kept:
            kept.append(note)
            continue

        prev = kept[-1]
        if note.start >= prev.end:
            kept.append(note)
            continue

        # Overlap.
        if outranks(note, prev):
            if note.start - prev.start >= min_length:
                prev.end = note.start
                kept.append(note)
            else:
                kept[-1] = note  # prev was too short to be worth keeping
        else:
            # Lower note hidden under the current one; give it the tail if any.
            if note.end - prev.end >= min_length:
                note.start = prev.end
                kept.append(note)

    return [n for n in kept if n.end - n.start >= min_length]


def estimate_tempo(wav_path: Path) -> tuple[float, float]:
    """Return (bpm, first_beat_time). Falls back to 120 bpm at t=0."""
    try:
        import librosa

        y, sr = librosa.load(str(wav_path), sr=None, mono=True)
        tempo, beats = librosa.beat.beat_track(y=y, sr=sr, units="time")
        bpm = float(np.atleast_1d(tempo)[0])
        if not (30.0 <= bpm <= 300.0):
            return 120.0, 0.0
        # Beat trackers routinely lock onto half or double time. Fold the
        # reading into the range most sheet music actually sits in.
        while bpm > 180.0:
            bpm /= 2.0
        while bpm < 70.0:
            bpm *= 2.0
        first_beat = float(beats[0]) if len(beats) else 0.0
        return round(bpm, 2), first_beat
    except Exception:
        log.exception("tempo estimation failed; defaulting to 120 bpm")
        return 120.0, 0.0
