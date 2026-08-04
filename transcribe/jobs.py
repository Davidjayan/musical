"""Background transcription jobs.

Uploads are processed off the request thread; the browser polls for progress.
Job state lives in memory, artefacts live under data/outputs/<job_id>/.
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import audio, pitch, score, sheet

log = logging.getLogger(__name__)

# Presets keep the UI to one dropdown instead of four raw model thresholds.
SENSITIVITY_PRESETS = {
    "low": {"onset_threshold": 0.65, "frame_threshold": 0.45, "min_confidence": 0.55},
    "balanced": {"onset_threshold": 0.50, "frame_threshold": 0.30, "min_confidence": 0.40},
    "high": {"onset_threshold": 0.35, "frame_threshold": 0.22, "min_confidence": 0.25},
}

GRID_DIVISIONS = {"eighth": 2, "sixteenth": 4, "thirtysecond": 8}

STAGES = [
    ("upload", "Reading media"),
    ("audio", "Preparing audio"),
    ("detect", "Detecting notes"),
    ("rhythm", "Finding tempo and rhythm"),
    ("engrave", "Engraving sheet music"),
    ("done", "Complete"),
]


@dataclass
class Options:
    sensitivity: str = "balanced"
    melody_only: bool = False
    grid: str = "sixteenth"
    tempo_override: float | None = None
    min_note_ms: float = 130.0
    title: str = "Untitled"

    @classmethod
    def from_form(cls, form, filename: str) -> "Options":
        def num(name, default, lo, hi):
            try:
                return min(hi, max(lo, float(form.get(name, default))))
            except (TypeError, ValueError):
                return default

        tempo_raw = (form.get("tempo_override") or "").strip()
        tempo = None
        if tempo_raw:
            try:
                tempo = min(300.0, max(30.0, float(tempo_raw)))
            except ValueError:
                tempo = None

        sensitivity = form.get("sensitivity", "balanced")
        grid = form.get("grid", "sixteenth")
        title = (form.get("title") or "").strip() or Path(filename).stem or "Untitled"

        return cls(
            sensitivity=sensitivity if sensitivity in SENSITIVITY_PRESETS else "balanced",
            melody_only=str(form.get("melody_only", "")).lower() in ("1", "true", "on", "yes"),
            grid=grid if grid in GRID_DIVISIONS else "sixteenth",
            tempo_override=tempo,
            min_note_ms=num("min_note_ms", 130.0, 40.0, 600.0),
            title=title[:120],
        )


@dataclass
class Job:
    id: str
    filename: str
    status: str = "queued"          # queued | running | done | error
    stage: str = "upload"
    progress: int = 0
    message: str = "Queued"
    error: str | None = None
    result: dict | None = None
    created: float = field(default_factory=time.time)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "filename": self.filename,
            "status": self.status,
            "stage": self.stage,
            "progress": self.progress,
            "message": self.message,
            "error": self.error,
            "result": self.result,
        }


class JobManager:
    def __init__(self, upload_root: Path, output_root: Path, workers: int = 2):
        self.upload_root = upload_root
        self.output_root = output_root
        self.upload_root.mkdir(parents=True, exist_ok=True)
        self.output_root.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="job")

    # -- lifecycle ---------------------------------------------------------

    def submit(
        self,
        source: Path,
        filename: str,
        options: Options,
        info: "audio.MediaInfo | None" = None,
    ) -> Job:
        job_id = uuid.uuid4().hex[:16]
        job = Job(id=job_id, filename=filename)
        with self._lock:
            self._jobs[job_id] = job
        self._pool.submit(self._run, job, source, options, info)
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def output_dir(self, job_id: str) -> Path:
        return self.output_root / job_id

    def _update(self, job: Job, stage: str, progress: int, message: str) -> None:
        job.stage = stage
        job.progress = progress
        job.message = message
        log.info("[%s] %s (%d%%)", job.id, message, progress)

    # -- the pipeline ------------------------------------------------------

    def _run(
        self,
        job: Job,
        source: Path,
        options: Options,
        info: audio.MediaInfo | None = None,
    ) -> None:
        out_dir = self.output_dir(job.id)
        out_dir.mkdir(parents=True, exist_ok=True)
        job.status = "running"

        try:
            self._update(job, "upload", 5, "Reading media")
            if info is None:
                info = audio.probe(source)

            self._update(job, "audio", 12, "Preparing audio")
            analysis_wav = audio.extract_analysis_wav(source, out_dir / "analysis.wav")
            media_path, media_kind = audio.make_playback_media(source, out_dir, info)

            self._update(job, "detect", 25, "Detecting notes")
            preset = SENSITIVITY_PRESETS[options.sensitivity]
            notes = pitch.transcribe(
                analysis_wav,
                onset_threshold=preset["onset_threshold"],
                frame_threshold=preset["frame_threshold"],
                minimum_note_length=options.min_note_ms,
                min_confidence=preset["min_confidence"],
            )

            notes = pitch.suppress_octave_artifacts(notes)
            notes = pitch.drop_range_outliers(notes)

            if options.melody_only:
                notes = pitch.keep_melody(notes)

            if not notes:
                raise ValueError(
                    "No notes were detected. Try raising the detection sensitivity, "
                    "or use a recording with clearer pitched content."
                )

            self._update(job, "rhythm", 62, "Finding tempo and rhythm")
            detected_bpm, first_beat = pitch.estimate_tempo(analysis_wav)
            bpm = options.tempo_override or detected_bpm
            split = score.choose_hand_split(notes)
            origin = score.time_origin(notes, bpm, first_beat)
            divisions = GRID_DIVISIONS[options.grid]

            notated = score.quantize_for_notation(
                notes, bpm=bpm, origin=origin, divisions=divisions, split=split
            )
            notated = score.collapse_to_chords(notated, split=split)

            self._update(job, "engrave", 78, "Engraving sheet music")
            midi_path = score.write_midi(
                notated, out_dir / "transcription.mid", bpm=bpm, origin=0.0, split=split
            )
            musicxml_path, meta = score.build_musicxml(
                midi_path,
                out_dir / "score.musicxml",
                title=options.title,
                bpm=bpm,
                split=split,
                divisions=divisions,
            )
            pdf_path, svg_paths = sheet.engrave(musicxml_path, out_dir)

            pitches = [n.pitch for n in notes]
            result = {
                "title": options.title,
                "duration": round(info.duration, 3),
                "mediaKind": media_kind,
                "mediaUrl": f"/api/jobs/{job.id}/media/{media_path.name}",
                "pdfUrl": f"/api/jobs/{job.id}/sheet.pdf",
                "midiUrl": f"/api/jobs/{job.id}/transcription.mid",
                "musicxmlUrl": f"/api/jobs/{job.id}/score.musicxml",
                "svgPages": [
                    f"/api/jobs/{job.id}/pages/{p.name}" for p in svg_paths
                ],
                "notes": [n.as_dict() for n in notes],
                "tempo": round(bpm, 1),
                "tempoDetected": round(detected_bpm, 1),
                "tempoOverridden": options.tempo_override is not None,
                "key": meta.get("key"),
                "measures": meta.get("measures"),
                "splitPitch": split,
                "melodyOnly": options.melody_only,
                "stats": {
                    "noteCount": len(notes),
                    "lowestPitch": min(pitches),
                    "highestPitch": max(pitches),
                    "pages": len(svg_paths),
                },
            }

            (out_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
            job.result = result
            job.status = "done"
            self._update(job, "done", 100, "Complete")

        except audio.MediaError as exc:
            self._fail(job, str(exc))
        except ValueError as exc:
            self._fail(job, str(exc))
        except Exception as exc:
            log.error("job %s crashed:\n%s", job.id, traceback.format_exc())
            self._fail(job, f"Transcription failed: {exc}")
        finally:
            # The original upload is only needed during processing.
            shutil.rmtree(source.parent, ignore_errors=True)

    def _fail(self, job: Job, message: str) -> None:
        job.status = "error"
        job.error = message
        job.message = message
        log.warning("job %s failed: %s", job.id, message)

    # -- housekeeping ------------------------------------------------------

    def purge_older_than(self, max_age_seconds: float) -> int:
        """Drop finished jobs and their artefacts once they go stale."""
        cutoff = time.time() - max_age_seconds
        removed = 0
        with self._lock:
            stale = [j for j in self._jobs.values() if j.created < cutoff]
            for job in stale:
                self._jobs.pop(job.id, None)
        for job in stale:
            shutil.rmtree(self.output_dir(job.id), ignore_errors=True)
            removed += 1
        return removed

    def active_job_count(self) -> int:
        """Jobs still queued or running. Used to time a safe restart."""
        return len(self._active_job_ids())

    def _active_job_ids(self) -> set[str]:
        with self._lock:
            return {
                job.id for job in self._jobs.values()
                if job.status in ("queued", "running")
            }

    def sweep_disk(self, staging_max_age_seconds: float = 6 * 3600) -> dict:
        """Delete everything on disk that no live job still needs.

        Unlike purge_older_than, this walks the filesystem rather than the
        in-memory job table, so it also reclaims directories orphaned by a
        restart - after one, the table is empty and those files would otherwise
        sit there forever.

        Directories belonging to a queued or running job are never touched.
        """
        active = self._active_job_ids()
        freed_bytes = 0
        outputs_removed = 0
        staging_removed = 0

        for entry in self._iter_dirs(self.output_root):
            if entry.name in active:
                continue
            freed_bytes += self._dir_size(entry)
            shutil.rmtree(entry, ignore_errors=True)
            outputs_removed += 1

        # Staging dirs are deleted as each job finishes, so anything lingering
        # here is debris from a crash. Age-gate it so an in-flight upload that
        # has no job yet is not pulled out from under itself.
        cutoff = time.time() - staging_max_age_seconds
        for entry in self._iter_dirs(self.upload_root):
            try:
                if entry.stat().st_mtime > cutoff:
                    continue
            except OSError:
                continue
            freed_bytes += self._dir_size(entry)
            shutil.rmtree(entry, ignore_errors=True)
            staging_removed += 1

        with self._lock:
            for job_id in [j for j in self._jobs if j not in active]:
                self._jobs.pop(job_id, None)

        summary = {
            "outputs_removed": outputs_removed,
            "staging_removed": staging_removed,
            "freed_mb": round(freed_bytes / (1024 * 1024), 1),
            "kept_active": len(active),
        }
        log.info(
            "nightly sweep: removed %d job folders and %d staging folders, "
            "freed %.1f MB, left %d active job(s) alone",
            outputs_removed, staging_removed, summary["freed_mb"], len(active),
        )
        return summary

    @staticmethod
    def _iter_dirs(root: Path):
        try:
            return [p for p in root.iterdir() if p.is_dir()]
        except OSError:
            return []

    @staticmethod
    def _dir_size(path: Path) -> int:
        total = 0
        try:
            for item in path.rglob("*"):
                if item.is_file():
                    try:
                        total += item.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return total
