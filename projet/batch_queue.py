"""Settings, persistent queue and background worker of the batch stems app.

The queue is saved to disk after every change, so the app can be closed at any time
and resumed later: a file that was being processed goes back to "pending" and is
redone from the start.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import traceback
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

APP_NAME = "Dust It Off!"
if sys.platform == "darwin":
    DATA_DIR = Path.home() / "Library" / "Application Support" / "DustItOff"
else:
    DATA_DIR = Path(os.environ.get("APPDATA", Path.home())) / "DustItOff"
OLD_DATA_DIR = DATA_DIR.with_name("TraktorStemsBatch")  # before the app was renamed
SETTINGS_FILE = DATA_DIR / "settings.json"
QUEUE_FILE = DATA_DIR / "queue.json"

AUDIO_EXTENSIONS = {".mp3", ".flac", ".wav"}

# Apple's true-VBR scale has 15 distinct levels; qaac rounds any other value to one of them.
TVBR_LEVELS = (0, 9, 18, 27, 36, 45, 54, 63, 73, 82, 91, 100, 109, 118, 127)
# Approximate average bitrate of stereo 44.1 kHz music at each level (it varies with the music)
TVBR_KBPS = {0: 40, 9: 45, 18: 75, 27: 80, 36: 95, 45: 105, 54: 115, 63: 135, 73: 150,
             82: 165, 91: 195, 100: 225, 109: 255, 118: 285, 127: 320}

OVERWRITE_NEVER = "never"
OVERWRITE_ALWAYS = "always"
OVERWRITE_IF_BETTER = "if_better"

PENDING, PROCESSING, DONE, SKIPPED, FAILED = "pending", "processing", "done", "skipped", "failed"
FINISHED = (DONE, SKIPPED, FAILED)

THUMBS_DIR = DATA_DIR / "thumbs"
LARGE_COVER_SIDE = 500  # the cover window of the queue


def large_cover_path(thumb: str | Path) -> Path:
    """The 500 px copy saved next to a thumbnail."""
    thumb = Path(thumb)
    return thumb.with_name(thumb.stem + "_large.png")


def migrate_old_data_dir() -> None:
    """Move settings, queue and thumbnails from the old app name's folder (once)."""
    if DATA_DIR.exists() or not OLD_DATA_DIR.is_dir():
        return
    try:
        OLD_DATA_DIR.rename(DATA_DIR)
    except OSError:
        return  # keep the old folder untouched; the app starts with defaults
    if QUEUE_FILE.exists():  # thumbnail paths are absolute
        old, new = (json.dumps(str(d))[1:-1] for d in (OLD_DATA_DIR, DATA_DIR))
        QUEUE_FILE.write_text(QUEUE_FILE.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")


migrate_old_data_dir()

COVER_MODE_EXACT = "exact"          # only covers found with 100% certainty
COVER_MODE_THRESHOLD = "threshold"  # covers found with at least cover_min_certainty %

# Cover art state of a queue item
COVER_PRESENT = "present"    # the source file already has one (copied into the stem file)
COVER_EXACT = "exact"        # found online with 100% certainty, added
COVER_ACCEPTED = "accepted"  # found online with >= the chosen certainty, added
COVER_IGNORED = "ignored"    # found online, certainty too low: not added
COVER_NOTFOUND = "notfound"  # searched online, nothing found
COVER_OFF = "off"            # no cover and the online search is turned off
COVER_ERROR = "error"        # the search failed (network...)


def _save_json(path: Path, data) -> None:
    """Write atomically, so a crash never leaves a truncated file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def audio_duration(path: str | Path) -> float:
    """Length of an audio file in seconds (0 if it can't be read). Reads the header only."""
    try:
        from mutagen import File as MutagenFile  # light import, no torch
        audio = MutagenFile(path)
        return float(audio.info.length) if audio is not None and audio.info else 0.0
    except Exception:
        return 0.0


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# --- Settings -------------------------------------------------------------------

@dataclass
class Settings:
    output_dir: str = str(Path.home() / "Music" / "Traktor Stems")
    tvbr: int = 127
    quality: int = 2
    overwrite: str = OVERWRITE_IF_BETTER
    keep_folder_structure: bool = True
    add_missing_covers: bool = True
    cover_mode: str = COVER_MODE_EXACT
    cover_min_certainty: int = 90  # %, used with COVER_MODE_THRESHOLD
    # Show the covers found online and let the user choose before any separation starts
    cover_report: bool = True
    # Measured speed of this PC: seconds of processing per second of audio (0 = not measured
    # yet). Updated after every file; used to estimate the time left.
    seconds_per_audio_second: float = 0.0

    @classmethod
    def load(cls) -> Settings:
        data = _load_json(SETTINGS_FILE) or {}
        known = {f.name for f in fields(cls)}
        settings = cls(**{k: v for k, v in data.items() if k in known})
        settings.tvbr = min(TVBR_LEVELS, key=lambda level: abs(level - int(settings.tvbr)))
        settings.quality = max(0, min(2, int(settings.quality)))
        settings.cover_min_certainty = max(0, min(100, int(settings.cover_min_certainty)))
        return settings

    def accepts_cover(self, certainty: int) -> bool:
        """Whether a cover found online with this certainty (0..100 %) gets added."""
        if certainty >= 100:
            return True
        return self.cover_mode == COVER_MODE_THRESHOLD and certainty >= self.cover_min_certainty

    def save(self) -> None:
        _save_json(SETTINGS_FILE, asdict(self))

    def qaac_args(self) -> list[str]:
        # --no-delay is not a quality setting: it keeps the stems aligned with the original
        return ["--tvbr", str(self.tvbr), "--quality", str(self.quality), "--no-delay"]


def encoding_rank(qaac_args: list[str]) -> tuple[int, int] | None:
    """(TVBR level, encoder quality) of qaac arguments, or None if not a TVBR encode."""
    def value(flag: str) -> int | None:
        try:
            return int(qaac_args[qaac_args.index(flag) + 1])
        except (ValueError, IndexError):
            return None
    tvbr = value("--tvbr")
    if tvbr is None:
        return None
    quality = value("--quality")
    return tvbr, 2 if quality is None else quality  # qaac's default quality is 2


# --- Queue ------------------------------------------------------------------------

@dataclass
class QueueItem:
    source: str
    rel_out: str  # output path relative to the output folder
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = PENDING
    message: str = ""
    output: str = ""
    seconds: float = 0.0
    progress: float = 0.0  # 0..1 while processing (not meaningful otherwise)
    cover_state: str = ""  # COVER_* ("" = not looked at yet)
    cover_certainty: int = 0  # %, online results
    cover_match: str = ""  # "Artist – Title (source)" of the online result
    cover_thumb: str = ""  # path of a small PNG of the cover (embedded or found)
    duration: float = 0.0  # length of the audio, seconds (0 = unknown)
    cover_found: str = ""  # file with the cover found online (full size), kept while queued
    cover_decided: bool = False  # the user chose to add it or not in the cover report

    @property
    def name(self) -> str:
        return Path(self.source).name


class QueueStore:
    """Thread-safe list of QueueItems, saved to QUEUE_FILE after every change."""

    def __init__(self, path: Path = QUEUE_FILE):
        self.path = path
        self.lock = threading.RLock()
        self.items: list[QueueItem] = []
        self.version = 0  # incremented on every change (the UI refreshes when it moves)
        known = {f.name for f in fields(QueueItem)}
        for data in (_load_json(path) or {}).get("items", []):
            item = QueueItem(**{k: v for k, v in data.items() if k in known})
            if item.status == PROCESSING:  # the app was closed mid-file: redo it
                item.status, item.message, item.progress = PENDING, "Interrupted, will restart", 0.0
            self.items.append(item)

    def save(self) -> None:
        with self.lock:
            self.version += 1
            _save_json(self.path, {"items": [asdict(i) for i in self.items]})

    def touch(self) -> None:
        """Signal a change that doesn't need saving (progress updates)."""
        with self.lock:
            self.version += 1

    def snapshot(self) -> tuple[int, list[QueueItem]]:
        with self.lock:
            return self.version, [QueueItem(**asdict(i)) for i in self.items]

    def add_paths(self, paths: list[Path], keep_folder_structure: bool) -> int:
        """Queue audio files and (recursively) folders; returns the number of files added."""
        candidates: list[tuple[Path, Path]] = []  # (file, path relative to the output folder)
        for path in paths:
            if path.is_dir():
                for file in sorted(path.rglob("*"), key=lambda p: str(p).lower()):
                    if file.is_file() and file.suffix.lower() in AUDIO_EXTENSIONS:
                        rel = file.relative_to(path.parent) if keep_folder_structure else Path(file.name)
                        candidates.append((file, rel))
            elif path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS:
                candidates.append((path, Path(path.name)))

        added = 0
        with self.lock:
            queued = {os.path.normcase(i.source) for i in self.items if i.status in (PENDING, PROCESSING)}
            taken = {i.rel_out.lower() for i in self.items}
            for file, rel in candidates:
                if os.path.normcase(str(file)) in queued:
                    continue
                rel_out = rel.with_name(f"{file.stem}.stem.mp4")
                if str(rel_out).lower() in taken:  # e.g. song.mp3 and song.flac side by side
                    rel_out = rel.with_name(f"{file.stem} ({file.suffix[1:].lower()}).stem.mp4")
                taken.add(str(rel_out).lower())
                queued.add(os.path.normcase(str(file)))
                self.items.append(QueueItem(source=str(file), rel_out=str(rel_out),
                                            duration=audio_duration(file)))
                added += 1
            if added:
                self.save()
        return added

    def fill_missing_durations(self) -> None:
        """Read the length of items queued before durations were recorded."""
        with self.lock:
            missing = [(i.id, i.source) for i in self.items if not i.duration and i.status == PENDING]
        if not missing:
            return
        durations = {item_id: audio_duration(source) for item_id, source in missing}
        with self.lock:
            for item in self.items:
                if durations.get(item.id):
                    item.duration = durations[item.id]
            self.save()

    def next_pending(self) -> QueueItem | None:
        with self.lock:
            return next((i for i in self.items if i.status == PENDING), None)

    def update(self, item_id: str, save: bool = True, **changes) -> None:
        with self.lock:
            for item in self.items:
                if item.id == item_id:
                    for k, v in changes.items():
                        setattr(item, k, v)
                    break
            self.save() if save else self.touch()

    def _drop(self, keep) -> None:
        with self.lock:
            dropped = [i for i in self.items if not keep(i)]
            self.items = [i for i in self.items if keep(i)]
            self.save()
        for item in dropped:
            if item.cover_thumb:
                Path(item.cover_thumb).unlink(missing_ok=True)
                large_cover_path(item.cover_thumb).unlink(missing_ok=True)
            if item.cover_found:
                Path(item.cover_found).unlink(missing_ok=True)

    def remove(self, item_id: str) -> None:
        self._drop(lambda i: i.id != item_id)

    def clear_all(self) -> None:
        self._drop(lambda i: False)

    def clear_finished(self) -> None:
        self._drop(lambda i: i.status not in (DONE, SKIPPED))

    def retry_failed(self) -> None:
        with self.lock:
            for item in self.items:
                if item.status == FAILED:
                    item.status, item.message, item.progress = PENDING, "", 0.0
            self.save()

    def get(self, item_id: str) -> QueueItem | None:
        """A copy of an item, or None if it was removed."""
        with self.lock:
            item = next((i for i in self.items if i.id == item_id), None)
            return QueueItem(**asdict(item)) if item else None

    def counts(self) -> dict[str, int]:
        with self.lock:
            counts = dict.fromkeys((PENDING, PROCESSING, DONE, SKIPPED, FAILED), 0)
            for item in self.items:
                counts[item.status] += 1
            return counts


# --- Worker -------------------------------------------------------------------------

class Cancelled(Exception):
    pass


class BatchWorker:
    """Processes the queue in a background thread.

    Pausing takes effect right away: the pipeline's progress callback blocks until
    resume (the file in progress keeps its place, models stay in GPU memory).

    Before separating anything, the cover art of every pending file is looked up (the
    "covers" phase). With the cover report on, the worker then waits until the user has
    chosen, in the app, which covers found online to add (submit_report).
    """

    def __init__(self, store: QueueStore, get_settings: Callable[[], Settings]):
        self.store = store
        self.get_settings = get_settings
        self.log_lines: deque[str] = deque(maxlen=500)
        self.current_id: str | None = None
        self.current_step = ""
        self.loading = False  # True while the models / torch are being imported
        self.finished_runs = 0  # +1 each time the queue runs out of pending files
        self.current_started = 0.0  # time.time() when the separation of the current file began
        # covers phase: (files looked up, files to look up, name of the current one)
        self.cover_phase: tuple[int, int, str] | None = None
        self.awaiting_report = False  # True while waiting for the user's cover choices
        self.report_ids: list[str] = []
        self._report_done = threading.Event()
        self._running = threading.Event()
        self._cancel_id: str | None = None
        self._thread: threading.Thread | None = None
        self._mts = None  # make_traktor_stems module, imported lazily (torch is slow to import)

    @property
    def running(self) -> bool:
        return self._running.is_set()

    def log(self, line: str) -> None:
        self.log_lines.append(f"{time.strftime('%H:%M:%S')}  {line}")
        self.store.touch()

    def start(self) -> None:
        self._running.set()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, name="stems-worker", daemon=True)
            self._thread.start()
        self.store.touch()

    def pause(self) -> None:
        self._running.clear()
        self.awaiting_report = False  # the report closes now, not when the worker wakes up
        self.store.touch()

    def cancel(self, item_id: str) -> None:
        """Abort the file in progress if it is item_id (it then gets removed by the caller)."""
        if self.current_id == item_id:
            self._cancel_id = item_id  # seen by _checkpoint within 0.2 s, even while paused

    def _checkpoint(self) -> None:
        """Called from the pipeline: blocks while paused, raises if the file was cancelled."""
        while True:
            if self._cancel_id is not None and self._cancel_id == self.current_id:
                raise Cancelled()
            if self._running.wait(0.2):
                if self._cancel_id is not None and self._cancel_id == self.current_id:
                    raise Cancelled()
                return

    def submit_report(self, add: dict[str, bool]) -> None:
        """The user's choices in the cover report: item id -> add the cover found."""
        for item_id, yes in add.items():
            item = self.store.get(item_id)
            if item is None:
                continue
            state = (COVER_EXACT if item.cover_certainty >= 100 else COVER_ACCEPTED) if yes else COVER_IGNORED
            self.store.update(item_id, save=False, cover_state=state, cover_decided=True)
        self.store.save()
        added = sum(add.values())
        self.log(f"Cover report: {added} cover(s) to add, {len(add) - added} left missing")
        self.awaiting_report = False
        self._report_done.set()

    def _loop(self) -> None:
        while True:
            self._running.wait()
            if not self._cover_phase():
                continue  # paused during the covers phase or the report
            item = self.store.next_pending()
            if item is None:
                self._running.clear()
                self.log("Queue finished")
                if self._mts is not None:
                    self._mts.free_models()
                self.finished_runs += 1
                self.store.touch()
                continue
            self._process(item)

    def _cover_phase(self) -> bool:
        """Look up the covers of the pending files, then wait for the report if it is on.

        Returns False if the queue was paused meanwhile.
        """
        settings = self.get_settings()
        _, items = self.store.snapshot()
        todo = [i for i in items if i.status == PENDING and not i.cover_state
                and self._should_encode(Path(settings.output_dir) / i.rel_out, settings)[0]]
        if todo:
            self.log(f"Looking for the cover art of {len(todo)} file(s)")
            for n, item in enumerate(todo):
                if not self.running:
                    self.cover_phase = None
                    self.store.touch()
                    return False
                if self.store.get(item.id) is None:  # removed meanwhile
                    continue
                self.cover_phase = (n, len(todo), item.name)
                self._lookup_cover(item, settings)
            self.cover_phase = None
            self.store.touch()
        if not (settings.cover_report and settings.add_missing_covers):
            return True
        _, items = self.store.snapshot()
        report = [i.id for i in items if i.status == PENDING and i.cover_found and not i.cover_decided]
        if not report:
            return True
        self.report_ids = report
        self._report_done.clear()
        self.awaiting_report = True
        self.log(f"Waiting for your choice of covers ({len(report)} found online)")
        self.store.touch()
        try:
            while not self._report_done.wait(0.2):
                if not self.running:
                    return False
            return True
        finally:
            self.awaiting_report = False
            self.report_ids = []
            self.store.touch()

    def _import_pipeline(self):
        if self._mts is None:
            self.loading = True
            self.store.touch()
            try:
                import make_traktor_stems as mts
            finally:
                self.loading = False
            # Models are reloaded for each file: it takes about a second, while keeping both
            # in GPU memory slowed the vocals pass down 4x on a 12 GB card.
            mts.KEEP_MODELS_LOADED = False
            import codec_setup
            mts.QAAC_EXE = codec_setup.QAAC_EXE  # where the app checks for / installs qaac
            self._mts = mts
            self.log(f"Separation device: {mts.DEVICE}")
        return self._mts

    def _process(self, item: QueueItem) -> None:
        settings = self.get_settings()
        out_path = Path(settings.output_dir) / item.rel_out
        self.current_id, self._cancel_id = item.id, None
        self.store.update(item.id, status=PROCESSING, message="Starting", progress=0.0, output=str(out_path))
        t0 = time.time()
        try:
            if not Path(item.source).is_file():
                raise FileNotFoundError(f"source file not found: {item.source}")
            proceed, reason = self._should_encode(out_path, settings)
            if not proceed:
                self.store.update(item.id, status=SKIPPED, message=reason, progress=1.0)
                self.log(f"Skipped {item.name}: {reason}")
                return
            cover = self._cover_to_add(item.id, settings)
            self._checkpoint()
            self.store.update(item.id, save=False, message="Loading the separation models")
            mts = self._import_pipeline()
            self._checkpoint()
            self.log(f"Processing {item.name}")
            self.current_started = started = time.time()  # after the cover search and torch import

            def progress(fraction: float, message: str) -> None:
                self.current_step = message
                self.store.update(item.id, save=False, progress=fraction, message=message)
                self._checkpoint()

            mts.make_traktor_stems(Path(item.source), out_path, settings.qaac_args(),
                                   progress=progress, log=lambda line: self.log(f"  {line.strip()}"),
                                   fallback_cover=cover)
            seconds = time.time() - t0
            self._record_speed(item, time.time() - started, settings)
            self.store.update(item.id, status=DONE, progress=1.0, seconds=seconds,
                              message=f"Done in {seconds:.0f} s ({reason})")
        except Cancelled:
            self.log(f"Cancelled {item.name}")
        except Exception as e:
            message = str(e)
            if isinstance(e, subprocess.CalledProcessError) and e.stderr:
                stderr = e.stderr.decode("utf-8", "replace") if isinstance(e.stderr, bytes) else e.stderr
                message = f"{Path(str(e.cmd[0])).name} failed: {stderr.strip().splitlines()[-1]}"
            self.store.update(item.id, status=FAILED, message=message, progress=0.0)
            self.log(f"Failed {item.name}: {message}")
            self.log(traceback.format_exc().strip().splitlines()[-1])
        finally:
            self.current_id, self._cancel_id, self.current_step = None, None, ""
            self.current_started = 0.0
            self.store.touch()

    def _record_speed(self, item: QueueItem, seconds: float, settings: Settings) -> None:
        """Update the measured speed (moving average, so a new graphics card is learnt quickly)."""
        duration = item.duration or audio_duration(item.source)
        if duration < 10 or seconds <= 0:
            return  # too short to be meaningful
        ratio = seconds / duration
        old = settings.seconds_per_audio_second
        settings.seconds_per_audio_second = round(ratio if old <= 0 else 0.6 * old + 0.4 * ratio, 4)
        try:
            settings.save()
        except OSError:  # e.g. saved at the same moment by the UI: kept in memory, saved later
            pass

    def _lookup_cover(self, item: QueueItem, settings: Settings) -> None:
        """Look at the source's cover art (embedded, or found online if search is on).

        A cover found online is kept in THUMBS_DIR until the file is processed; whether it
        is added is decided then (or in the cover report). The source is never modified.
        """
        import cover_lookup  # light import (mutagen, urllib)
        self.store.update(item.id, save=False, message="Looking for the cover art")
        changes: dict = {"cover_certainty": 0, "cover_match": "", "cover_found": "",
                         "cover_decided": False, "message": ""}
        try:
            found = cover_lookup.find_cover(Path(item.source), settings.add_missing_covers)
            if found.embedded:
                changes["cover_state"] = COVER_PRESENT
            elif not settings.add_missing_covers:
                changes["cover_state"] = COVER_OFF
            elif found.data is None or cover_lookup.image_mime(found.data) is None:
                changes["cover_state"] = COVER_NOTFOUND
                changes["cover_match"] = f"searched: {found.query}" if found.query else "no title to search for"
            else:
                certainty = int(found.score * 100)  # never rounds up to 100
                changes["cover_certainty"], changes["cover_match"] = certainty, found.match
                changes["cover_state"] = self._rule_state(certainty, settings)
                path = THUMBS_DIR / f"{item.id}_found"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(found.data)
                changes["cover_found"] = str(path)
            thumb = THUMBS_DIR / f"{item.id}.png"
            if found.data and cover_lookup.thumbnail(found.data, thumb):
                changes["cover_thumb"] = str(thumb)
                cover_lookup.thumbnail(found.data, large_cover_path(thumb), LARGE_COVER_SIDE)
            else:
                changes["cover_thumb"] = ""
        except Exception as e:  # a failed search never fails the file
            changes.update(cover_state=COVER_ERROR, cover_match=f"search failed: {e}", cover_thumb="")
        self.store.update(item.id, **changes)
        label = {COVER_PRESENT: "already present", COVER_EXACT: "found (100%)",
                 COVER_ACCEPTED: f"found ({changes['cover_certainty']}%)",
                 COVER_IGNORED: f"found ({changes['cover_certainty']}%), below your threshold",
                 COVER_NOTFOUND: "not found", COVER_OFF: "missing (search off)",
                 COVER_ERROR: changes["cover_match"]}[changes["cover_state"]]
        self.log(f"Cover of {item.name}: {label}" + (f" — {changes['cover_match']}"
                                                     if changes["cover_match"] and changes["cover_state"] != COVER_ERROR else ""))

    @staticmethod
    def _rule_state(certainty: int, settings: Settings) -> str:
        """Cover state given by the settings alone (no report choice)."""
        if not settings.accepts_cover(certainty):
            return COVER_IGNORED
        return COVER_EXACT if certainty >= 100 else COVER_ACCEPTED

    def _cover_to_add(self, item_id: str, settings: Settings) -> bytes | None:
        """The cover to add to the stem file being made, or None."""
        item = self.store.get(item_id)
        if item is None:
            return None
        if not item.cover_state:  # not looked at yet (e.g. lookup interrupted)
            self._lookup_cover(item, settings)
            item = self.store.get(item_id)
        if not item.cover_found:
            return None
        if item.cover_decided:  # chosen in the report
            add = item.cover_state in (COVER_EXACT, COVER_ACCEPTED)
        else:  # the settings decide, as they are now
            add = settings.add_missing_covers and settings.accepts_cover(item.cover_certainty)
            self.store.update(item_id, cover_state=self._rule_state(item.cover_certainty, settings)
                              if settings.add_missing_covers else COVER_OFF)
        try:  # the file stays until the item leaves the queue (a failed file may be retried)
            return Path(item.cover_found).read_bytes() if add else None
        except OSError:
            return None

    def _should_encode(self, out_path: Path, settings: Settings) -> tuple[bool, str]:
        if not out_path.exists():
            return True, "new"
        if settings.overwrite == OVERWRITE_ALWAYS:
            return True, "overwritten"
        if settings.overwrite == OVERWRITE_NEVER:
            return False, "a stem file already exists"
        # OVERWRITE_IF_BETTER: compare with the settings recorded in the existing file
        from mutagen.mp4 import MP4  # light import, no torch
        try:
            values = (MP4(out_path).tags or {}).get("----:com.apple.iTunes:STEMS_ENCODING")
            existing = json.loads(bytes(values[0]).decode("utf-8")) if values else None
        except Exception:
            existing = None
        old_rank = encoding_rank(existing.get("qaac_args", [])) if existing else None
        new_rank = encoding_rank(settings.qaac_args())
        if old_rank is None:
            return False, "existing stem file was not made by this app, left untouched"
        if new_rank > old_rank:
            return True, f"replaced TVBR {old_rank[0]} / quality {old_rank[1]}"
        return False, f"existing file has equal or better quality (TVBR {old_rank[0]} / quality {old_rank[1]})"
