"""Note events -> engraved-ready MusicXML.

The transcriber gives us free-floating notes in seconds. Turning that into
readable notation means picking a time origin on a beat, quantising to a
sensible rhythmic grid, and splitting the material across a grand staff.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path

import pretty_midi

from .pitch import Note

log = logging.getLogger(__name__)

MIDDLE_C = 60
DEFAULT_SPLIT = MIDDLE_C


def choose_hand_split(notes: list[Note]) -> int:
    """Pitch at/above which a note is written on the treble staff."""
    if not notes:
        return DEFAULT_SPLIT

    pitches = sorted(n.pitch for n in notes)
    above = sum(1 for p in pitches if p >= DEFAULT_SPLIT)
    share = above / len(pitches)

    # Middle C is the conventional split and keeps the result familiar, but if
    # essentially everything lands on one staff we rebalance around the median.
    if 0.15 <= share <= 0.85:
        return DEFAULT_SPLIT

    median = pitches[len(pitches) // 2]
    return int(min(72, max(48, median)))


def time_origin(notes: list[Note], bpm: float, first_beat: float) -> float:
    """Beat-aligned t=0 for the score, backed up to before the first note."""
    if not notes:
        return 0.0

    beat = 60.0 / bpm
    first_start = min(n.start for n in notes)

    # Walk the detected beat grid back to the last beat at or before the first
    # note, so the score opens on music rather than on bars of rest.
    origin = first_beat
    if first_beat > first_start:
        beats_back = math.ceil((first_beat - first_start) / beat)
        origin = first_beat - beats_back * beat

    # Never start before the recording does; a few ms of clamping is harmless.
    while origin < 0:
        origin += beat
    return origin


def quantize_for_notation(
    notes: list[Note],
    *,
    bpm: float,
    origin: float,
    divisions: int = 4,
    split: int = DEFAULT_SPLIT,
) -> list[Note]:
    """Snap notes onto a rhythmic grid, returning them in score time.

    A transcriber reports when a note stopped *sounding*, which is reliably a
    little before the beat it was written on. Rounding both edges to the
    nearest grid step (rather than truncating) turns those near-misses back
    into the clean quarters and eighths a player expects to read.

    `divisions` is the grid resolution per beat: 4 gives sixteenth notes.
    """
    if not notes:
        return []

    beat = 60.0 / bpm
    grid = 1.0 / divisions  # in beats

    snapped: list[Note] = []
    for note in notes:
        start_beats = (note.start - origin) / beat
        end_beats = (note.end - origin) / beat

        q_start = round(start_beats / grid) * grid
        q_end = round(end_beats / grid) * grid
        if q_start < 0:
            q_start = 0.0
        if q_end <= q_start:
            q_end = q_start + grid

        snapped.append(
            Note(
                start=q_start * beat,
                end=q_end * beat,
                pitch=note.pitch,
                velocity=note.velocity,
                confidence=note.confidence,
            )
        )

    # Snapping can push repeated notes of one pitch into each other; fuse those
    # so the engraver writes one long note instead of an unplayable stutter.
    snapped.sort(key=lambda n: (n.pitch, n.start))
    merged: list[Note] = []
    for note in snapped:
        if merged and merged[-1].pitch == note.pitch and note.start < merged[-1].end:
            merged[-1].end = max(merged[-1].end, note.end)
            merged[-1].confidence = max(merged[-1].confidence, note.confidence)
        else:
            merged.append(note)

    _fill_release_gaps(merged, grid_seconds=grid * beat, split=split)

    merged.sort(key=lambda n: (n.start, n.pitch))
    return merged


def _fill_release_gaps(
    notes: list[Note],
    *,
    grid_seconds: float,
    split: int,
    max_gap_steps: int = 2,
) -> None:
    """Stretch notes that stop just short of the next attack, in place.

    Pitch detection reports the moment a note stops sounding, which for a
    decaying instrument is well before the beat it is written to. Left alone
    that litters the score with sixteenth rests; closing gaps of a step or two
    restores the quarters and halves that were actually played.
    """
    tolerance = grid_seconds * max_gap_steps + 1e-6

    for hand in (True, False):
        staff = sorted(
            (n for n in notes if (n.pitch >= split) == hand),
            key=lambda n: n.start,
        )
        for index, note in enumerate(staff):
            next_onset = None
            for candidate in staff[index + 1:]:
                if candidate.start > note.start:
                    next_onset = candidate.start
                    break
            if next_onset is None:
                continue
            gap = next_onset - note.end
            if 0 < gap <= tolerance:
                note.end = next_onset


def collapse_to_chords(
    notes: list[Note],
    *,
    split: int = DEFAULT_SPLIT,
    max_voices: int = 5,
) -> list[Note]:
    """Make each staff a single voice of block chords.

    Raw transcription output has notes starting and stopping independently. A
    notation engine must render that as several simultaneous voices, which for
    machine-detected music comes out as a thicket of fragmented rests and
    collided stems rather than anything a pianist would read.

    Since the exact inner voicing is guesswork anyway, we trade it for
    legibility: notes sharing an onset become one chord, and each chord is cut
    off at the next onset so nothing in a staff ever overlaps.
    """
    if not notes:
        return []

    result: list[Note] = []

    for upper_staff in (True, False):
        staff = sorted(
            (n for n in notes if (n.pitch >= split) == upper_staff),
            key=lambda n: (n.start, n.pitch),
        )
        if not staff:
            continue

        groups: list[list[Note]] = []
        for note in staff:
            if groups and abs(groups[-1][0].start - note.start) < 1e-6:
                groups[-1].append(note)
            else:
                groups.append([note])

        for index, group in enumerate(groups):
            start = group[0].start
            end = max(n.end for n in group)
            if index + 1 < len(groups):
                # Truncate at the next attack; a real gap stays a rest.
                end = min(end, groups[index + 1][0].start)
            if end <= start:
                continue

            # Ten fingers, and a five-note stack is already a lot to read.
            for note in sorted(group, key=lambda n: -n.confidence)[:max_voices]:
                result.append(
                    Note(
                        start=start,
                        end=end,
                        pitch=note.pitch,
                        velocity=note.velocity,
                        confidence=note.confidence,
                    )
                )

    result.sort(key=lambda n: (n.start, n.pitch))
    return result


def write_midi(
    notes: list[Note],
    dest: Path,
    *,
    bpm: float,
    origin: float,
    split: int,
) -> Path:
    """Two-track MIDI (right hand / left hand), time-shifted to the origin."""
    pm = pretty_midi.PrettyMIDI(initial_tempo=bpm)
    right = pretty_midi.Instrument(program=0, name="Right hand")
    left = pretty_midi.Instrument(program=0, name="Left hand")

    for note in notes:
        start = max(0.0, note.start - origin)
        end = max(start + 1e-3, note.end - origin)
        target = right if note.pitch >= split else left
        target.notes.append(
            pretty_midi.Note(
                velocity=note.velocity, pitch=note.pitch, start=start, end=end
            )
        )

    # A part with no notes confuses downstream notation; keep only what we have,
    # but always keep at least one so the file is valid.
    pm.instruments = [i for i in (right, left) if i.notes] or [right]
    pm.write(str(dest))
    return dest


def build_musicxml(
    midi_path: Path,
    dest: Path,
    *,
    title: str,
    bpm: float,
    split: int,
    divisions: int = 4,
) -> tuple[Path, dict]:
    """Parse the MIDI with music21, dress it up as piano notation, export."""
    from music21 import clef, converter, instrument, key, layout, metadata, stream, tempo

    score = converter.parse(
        str(midi_path),
        format="midi",
        quantizePost=True,
        # Notes are already snapped to this grid; matching it here keeps
        # music21 from re-quantising onto a conflicting one.
        quarterLengthDivisors=(divisions,),
    )

    parts = list(score.parts)
    if not parts:
        raise ValueError("The transcription produced no notated material.")

    # music21 orders parts as we wrote the MIDI tracks: right hand first.
    for index, part in enumerate(parts):
        part.insert(0, instrument.Piano())
        wanted = clef.TrebleClef() if index == 0 else clef.BassClef()
        first = part.getElementsByClass(stream.Measure).first()
        target = first if first is not None else part
        for existing in list(target.getElementsByClass(clef.Clef)):
            target.remove(existing)
        target.insert(0, wanted)
        # Standard piano sheet music braces the staves without labelling them.
        part.partName = ""
        part.partAbbreviation = ""

    detected_key = None
    try:
        detected_key = score.analyze("key")
    except Exception:
        log.warning("key analysis failed", exc_info=True)

    if detected_key is not None:
        for part in parts:
            first = part.getElementsByClass(stream.Measure).first()
            target = first if first is not None else part
            for existing in list(target.getElementsByClass(key.KeySignature)):
                target.remove(existing)
            target.insert(0, key.KeySignature(detected_key.sharps))

    # The MIDI import already carries a metronome mark; replace it with a
    # single rounded one rather than stacking a second on top.
    for part in parts:
        for mark in list(part.recurse().getElementsByClass(tempo.MetronomeMark)):
            mark.activeSite.remove(mark)
    first_part_measure = parts[0].getElementsByClass(stream.Measure).first()
    (first_part_measure or parts[0]).insert(0, tempo.MetronomeMark(number=round(bpm)))

    score.insert(0, metadata.Metadata())
    score.metadata.title = title
    score.metadata.composer = "Transcribed by Musical"

    if len(parts) > 1:
        score.insert(0, layout.StaffGroup(parts, symbol="brace", barTogether=True))

    try:
        score.makeNotation(inPlace=True)
    except Exception:
        log.warning("makeNotation failed; exporting unrefined score", exc_info=True)

    score.write("musicxml", fp=str(dest))

    measures = len(parts[0].getElementsByClass(stream.Measure))
    return dest, {
        "key": detected_key.name if detected_key is not None else None,
        "measures": measures,
        "staves": len(parts),
        "split_pitch": split,
    }
