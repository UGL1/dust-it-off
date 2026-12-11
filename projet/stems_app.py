"""Dust It Off!: a Flet desktop app that turns audio files into Traktor stem files.

Uses the pipeline of make_traktor_stems.py (Kim Mel-Band RoFormer for vocals,
BS-RoFormer SW for drums / bass / other, exact-sum residual distribution, Apple AAC
via qaac, NI Stems MP4 with the original's tags and cover art).

Run with  `uv run stems_app.py`.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path


MACOS = sys.platform == "darwin"


def prepare_frozen_app() -> None:
    """Set up the package (PyInstaller, see packaging/): bundled tools and no console.

    Windows layout:  DustItOff.exe, _internal/ (Python, torch...), _internal/ffmpeg/,
    _internal/flet_client/flet.exe (the Flet window).
    macOS layout:    Dust It Off.app, with ffmpeg/ in the bundle; the Flet window is a
    bundled archive that flet unpacks into ~/.flet/client at the first start.
    """
    if not getattr(sys, "frozen", False):
        return
    bundle = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    os.environ["PATH"] = str(bundle / "ffmpeg") + os.pathsep + os.environ.get("PATH", "")
    if not MACOS:
        os.environ.setdefault("FLET_VIEW_PATH", str(bundle / "flet_client"))
    if MACOS or sys.stdout is None or sys.stderr is None:  # windowed app: print() needs somewhere to go
        if MACOS:
            log_dir = Path.home() / "Library" / "Logs" / "DustItOff"
        else:
            log_dir = Path(os.environ.get("APPDATA", Path.home())) / "DustItOff"
        log_dir.mkdir(parents=True, exist_ok=True)
        log = open(log_dir / "app.log", "w", encoding="utf-8", buffering=1, errors="replace")
        sys.stdout = sys.stdout or log
        sys.stderr = sys.stderr or log


prepare_frozen_app()

import flet as ft  # noqa: E402

import batch_queue as bq  # noqa: E402
import codec_setup as cs  # noqa: E402

REFRESH_SECONDS = 0.3
COMPUTER = "Mac" if MACOS else "PC"
SHUTDOWN_DELAY = 60  # seconds of countdown before shutting the PC down

ASSETS = Path(__file__).resolve().parent / "assets"
LOGO = ASSETS / "logo_wordmark.png"  # transparent background, made by assets/make_logo.py
ICON = ASSETS / "icon.ico"
LOGO_HEIGHT = 40
TIP_URL = "https://buymeacoffee.com/ugli"
BMC_YELLOW = "#FFDD00"  # Buy Me a Coffee's brand colours
BMC_DARK = "#0D0C22"
BMC_LOGO = ASSETS / "bmc-logo.svg"  # official cup, cdn.buymeacoffee.com/buttons/bmc-new-btn-logo.svg

STATUS_ICONS = {
    bq.PENDING: (ft.Icons.SCHEDULE, ft.Colors.ON_SURFACE_VARIANT),
    bq.PROCESSING: (ft.Icons.AUTORENEW, ft.Colors.PRIMARY),
    bq.DONE: (ft.Icons.CHECK_CIRCLE, ft.Colors.TERTIARY),
    bq.SKIPPED: (ft.Icons.SKIP_NEXT, ft.Colors.SECONDARY),
    bq.FAILED: (ft.Icons.ERROR, ft.Colors.ERROR),
}

THUMB_SIZE = 52

# --- Colours, after Traktor Pro 4's dark interface ------------------------------------
TK_BACKGROUND = "#0E0E0F"   # window background (between the panels)
TK_PANEL = "#18181A"        # decks / browser panels
TK_PANEL_HIGH = "#232325"   # buttons, fields (CUE, CUP...)
TK_PANEL_HIGHEST = "#2C2C2F"
TK_OUTLINE = "#3A3A3D"
TK_TEXT = "#D2D2D2"
TK_TEXT_DIM = "#8C8C8F"
TK_BLUE = "#3D8BFF"         # MASTER / QUANT / SNAP buttons
TK_SELECTION = "#23416E"    # selected item of the browser ("Track Collection")
TK_ORANGE = "#FF7A1A"       # deck letter, gain knob
TK_GREEN = "#4CC27A"
TK_RED = "#F0453A"          # play head


def traktor_theme() -> ft.Theme:
    return ft.Theme(
        color_scheme=ft.ColorScheme(
            primary=TK_BLUE, on_primary="#FFFFFF",
            primary_container=TK_SELECTION, on_primary_container="#E3ECFA",
            secondary=TK_ORANGE, on_secondary="#000000",
            secondary_container="#4A2A12", on_secondary_container="#FFD9BF",
            tertiary=TK_GREEN, on_tertiary="#000000",
            error=TK_RED, on_error="#FFFFFF",
            surface=TK_PANEL, on_surface=TK_TEXT, on_surface_variant=TK_TEXT_DIM,
            surface_container_lowest=TK_BACKGROUND, surface_container_low=TK_PANEL,
            surface_container=TK_PANEL, surface_container_high=TK_PANEL_HIGH,
            surface_container_highest=TK_PANEL_HIGHEST,
            outline=TK_OUTLINE, outline_variant="#2A2A2D",
            inverse_surface=TK_TEXT, on_inverse_surface=TK_BACKGROUND,
            surface_tint="#00000000",  # no blue tint on raised surfaces
        ),
        scaffold_bgcolor=TK_BACKGROUND,
        divider_color=TK_OUTLINE,
        tooltip_theme=ft.TooltipTheme(
            decoration=ft.BoxDecoration(bgcolor=TK_PANEL_HIGHEST, border_radius=4,
                                        border=ft.Border.all(1, TK_OUTLINE)),
            text_style=ft.TextStyle(color=TK_TEXT, size=12),
        ),
    )


def cover_label(item: bq.QueueItem) -> tuple[str, str, str]:
    """(text, color, icon) of an item's cover art state."""
    n = item.cover_certainty
    # before the file is processed the choice can still change (settings, cover report)
    later = item.status == bq.PENDING
    added = "to add" if later else "added"
    ignored = ("left missing (your choice)" if item.cover_decided
               else "below your certainty setting" if later else "ignored")
    return {
        bq.COVER_PRESENT: ("Cover already present", ft.Colors.ON_SURFACE_VARIANT, ft.Icons.IMAGE),
        bq.COVER_EXACT: (f"Cover found, 100% certain — {added}", ft.Colors.TERTIARY, ft.Icons.VERIFIED),
        bq.COVER_ACCEPTED: (f"Cover found, {n}% certain — {added}", ft.Colors.PRIMARY, ft.Icons.ADD_PHOTO_ALTERNATE),
        bq.COVER_IGNORED: (f"Cover found, {n}% certain — {ignored}", ft.Colors.SECONDARY, ft.Icons.HIDE_IMAGE),
        bq.COVER_NOTFOUND: ("Cover not found", ft.Colors.ERROR, ft.Icons.IMAGE_NOT_SUPPORTED),
        bq.COVER_OFF: ("No cover (online search turned off)", ft.Colors.ON_SURFACE_VARIANT,
                       ft.Icons.IMAGE_NOT_SUPPORTED),
        bq.COVER_ERROR: ("Cover search failed", ft.Colors.ERROR, ft.Icons.IMAGE_NOT_SUPPORTED),
    }.get(item.cover_state, ("", ft.Colors.ON_SURFACE_VARIANT, ft.Icons.MUSIC_NOTE))

# --- Tooltips of the Settings tab --------------------------------------------------

TIP_OUTPUT = ("Folder where the .stem.mp4 files are written.\n"
              "Changing it applies to files not processed yet.")
TIP_STRUCTURE = ("When you add a folder, recreate its sub-folders inside the output folder\n"
                 "(e.g. Music/House/a.mp3 -> <output>/House/a.stem.mp4).\n"
                 "Off: every stem file goes directly into the output folder.\n"
                 "Applies to files added after the change.")
TIP_OVERWRITE = "What to do when the stem file of a track already exists in the output folder."
TIP_NEVER = "Keep the existing file and skip the track."
TIP_ALWAYS = "Always process the track again and replace the existing file."
TIP_IF_BETTER = ("Replace the existing file only if it was made by this app with lower\n"
                 "encoding settings (lower TVBR level, or same level and lower encoder quality).\n"
                 "Files made by other tools are never replaced in this mode.")
TIP_TVBR = ("Apple AAC true variable bitrate (qaac --tvbr): the encoder keeps a constant\n"
            "quality and spends as many bits as each passage needs.\n"
            "Higher = better sound, bigger files. Apple's scale has 15 steps (0 to 127).\n"
            "  ~195 kbps (91): transparent for most listeners\n"
            "  ~255 kbps (109): transparent for nearly everyone\n"
            "  ~320 kbps (127): maximum, goes above 320 kbps where the music needs it\n"
            "Bitrates are averages for stereo 44.1 kHz music; quiet or simple stems use far less.")
TIP_QUALITY = ("How hard the encoder searches for the best encoding (qaac --quality).\n"
               "It does not change the file size much, only the encoding time:\n"
               "  0 = fastest, 1 = balanced, 2 = best (recommended; encoding is a small part\n"
               "  of the total time, separation takes most of it).")
TIP_COVERS = ("When a track has no cover art, search for it online (Apple Music, then Deezer)\n"
              "using its artist and title (tags, or a file name like 'Artist - Title (Mix)').\n"
              "A cover found is added to the stem file only; the original file is not modified.\n"
              "Tracks that already have a cover keep it.")
TIP_COVER_EXACT = ("Add a cover only when title and artist match exactly (version / mix included).\n"
                   "Safest: no wrong cover, but fewer covers added.")
TIP_COVER_THRESHOLD = ("Also add covers whose match is less certain, down to the percentage below.\n"
                       "The certainty compares the title (version / mix included) and requires an\n"
                       "artist in common; without one, it is halved.\n"
                       "Around 90%: usually the same track with a slightly different title\n"
                       "(e.g. 'Radio Edit' instead of 'Extended Mix').\n"
                       "Below about 70%, wrong covers become likely.")
TIP_CERTAINTY = ("Minimum certainty for a cover found online to be added.\n"
                 "Covers below it are shown in the queue as 'ignored' but not added.\n"
                 "Applies to files not processed yet.")
TIP_REPORT = ("Before separating anything, show the covers found online for the queued files,\n"
              "with their certainty, and choose one by one which ones to add.\n"
              "Covers at or above your certainty setting are selected by default.\n"
              "The queue waits for your choice.\n"
              "Off: covers are added according to the certainty setting alone.")
TIP_SHUTDOWN = (f"When the last file of the queue is processed, shut down the {COMPUTER}\n"
                f"(after a {SHUTDOWN_DELAY}-second countdown you can cancel).\n"
                "Applies to this session only: the switch is off at every launch.")
TIP_MODELS = ("The separation models are fixed:\n"
              "  Vocals: Kim's Mel-Band RoFormer\n"
              "  Drums / bass / other: BS-RoFormer SW (guitar and piano merged into other)\n"
              "The 4 stems add up exactly to the original before encoding.")


def format_duration(seconds: float) -> str:
    """'less than a minute', '12 min', '1 h 05 min'."""
    if seconds < 60:
        return "less than a minute"
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60:02d} min"


def existing_folder(path: str) -> str | None:
    """Closest existing folder to path (the Windows folder dialog fails on a missing one)."""
    try:
        p = Path(path).expanduser()
        while not p.is_dir():
            if p.parent == p:
                return None
            p = p.parent
        return str(p)
    except (OSError, ValueError):
        return None


def info_icon(tooltip: str) -> ft.Icon:
    return ft.Icon(ft.Icons.INFO_OUTLINE, size=18, color=ft.Colors.ON_SURFACE_VARIANT, tooltip=tooltip)


def section_title(text: str, tooltip: str) -> ft.Row:
    return ft.Row([ft.Text(text, size=16, weight=ft.FontWeight.W_600), info_icon(tooltip)], spacing=6)


class QueueRow:
    """One line of the queue list."""

    def __init__(self, app: StemsApp, item: bq.QueueItem):
        self.app, self.item_id = app, item.id
        self.icon = ft.Icon(STATUS_ICONS[item.status][0], size=22)
        self.title = ft.Text(item.name, weight=ft.FontWeight.W_500, no_wrap=True,
                             overflow=ft.TextOverflow.ELLIPSIS)
        self.subtitle = ft.Text(size=12, color=ft.Colors.ON_SURFACE_VARIANT, no_wrap=True,
                                overflow=ft.TextOverflow.ELLIPSIS)
        self.bar = ft.ProgressBar(width=180, value=0, visible=False)
        self.remove = ft.IconButton(ft.Icons.CLOSE, icon_size=18, on_click=self.on_remove)
        self.reveal = ft.IconButton(ft.Icons.FOLDER_OPEN, icon_size=18, visible=False,
                                    tooltip="Show in Finder" if MACOS else "Open in Explorer",
                                    on_click=self.on_reveal)
        self.thumb = ft.Container(width=THUMB_SIZE, height=THUMB_SIZE, border_radius=6,
                                  bgcolor=ft.Colors.SURFACE_CONTAINER_HIGHEST,
                                  clip_behavior=ft.ClipBehavior.ANTI_ALIAS, alignment=ft.Alignment.CENTER,
                                  on_click=self.on_thumb_click)
        self.item = item
        self.cover_icon = ft.Icon(ft.Icons.IMAGE, size=14)
        self.cover_text = ft.Text(size=12, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS)
        self.cover_line = ft.Row([self.cover_icon, self.cover_text], spacing=4, visible=False)
        self.control = ft.Container(
            padding=ft.Padding.symmetric(vertical=4, horizontal=8),
            content=ft.Row(
                [self.thumb, self.icon,
                 ft.Column([self.title, self.subtitle, self.cover_line], spacing=0, expand=True),
                 self.bar, self.reveal, self.remove],
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
        )
        self.key = None
        self.thumb_key = None
        self.set(item)

    def set_thumb(self, item: bq.QueueItem) -> None:
        key = (item.cover_thumb, item.cover_state, item.status, item.cover_decided)
        if key == self.thumb_key:
            return
        self.thumb_key = key
        data = None
        if item.cover_thumb:
            try:
                data = Path(item.cover_thumb).read_bytes()
            except OSError:
                pass
        text, color, icon = cover_label(item)
        if data:
            # Bytes rather than a path: a re-processed file reuses the same thumbnail path
            self.thumb.content = ft.Image(src=data, width=THUMB_SIZE, height=THUMB_SIZE, fit=ft.BoxFit.COVER,
                                          opacity=0.35 if item.cover_state == bq.COVER_IGNORED else 1.0)
        else:
            self.thumb.content = ft.Icon(icon, size=24, color=ft.Colors.ON_SURFACE_VARIANT)
        tip = text
        if item.cover_match:
            tip += f"\n{item.cover_match}"
        if data:
            tip += "\nClick to enlarge"
        self.thumb.tooltip = tip or "Cover art: not looked at yet"
        self.cover_line.visible = bool(text)
        self.cover_text.value, self.cover_text.color = text, color
        self.cover_icon.icon, self.cover_icon.color = icon, color
        self.cover_line.tooltip = item.cover_match or None

    def set(self, item: bq.QueueItem) -> None:
        self.item = item
        self.set_thumb(item)
        key = (item.status, item.message, round(item.progress, 3), item.output)
        if key == self.key:
            return
        self.key = key
        self.icon.icon, self.icon.color = STATUS_ICONS[item.status]
        self.title.tooltip = f"{item.source}\n-> {item.output or item.rel_out}"
        if item.status == bq.PENDING:
            self.subtitle.value = item.message or str(Path(item.source).parent)
        elif item.status == bq.PROCESSING:
            self.subtitle.value = item.message
        elif item.status == bq.DONE:
            self.subtitle.value = f"{item.message}  ->  {item.output}"
        else:
            self.subtitle.value = item.message
        self.subtitle.color = ft.Colors.ERROR if item.status == bq.FAILED else ft.Colors.ON_SURFACE_VARIANT
        self.bar.visible = item.status == bq.PROCESSING
        self.reveal.visible = item.status in (bq.DONE, bq.SKIPPED) and bool(item.output)
        self.bar.value = item.progress
        self.remove.tooltip = ("Cancel this file and remove it from the queue"
                               if item.status == bq.PROCESSING else "Remove from the queue")

    def on_remove(self, e) -> None:
        self.app.remove_item(self.item_id)

    def on_reveal(self, e) -> None:
        self.app.reveal_in_explorer(self.item.output)

    def on_thumb_click(self, e) -> None:
        if self.item.cover_thumb:
            self.app.show_cover(self.item)


class CoverReport:
    """Dialog listing the covers found online: the user picks which ones get added."""

    PREVIEW = 300

    def __init__(self, app: StemsApp, items: list[bq.QueueItem]):
        self.app = app
        s = app.settings
        self.boxes: dict[str, ft.Checkbox] = {}
        rows = []
        for item in items:
            box = ft.Checkbox(value=s.accepts_cover(item.cover_certainty), on_change=self.on_change)
            self.boxes[item.id] = box
            n = item.cover_certainty
            color = (ft.Colors.TERTIARY if n >= 100 else
                     ft.Colors.PRIMARY if s.accepts_cover(n) else ft.Colors.SECONDARY)
            thumb = (ft.Image(src=Path(item.cover_thumb).read_bytes(), width=56, height=56, fit=ft.BoxFit.COVER)
                     if item.cover_thumb and Path(item.cover_thumb).exists()
                     else ft.Icon(ft.Icons.IMAGE, size=24))
            rows.append(ft.Container(
                padding=ft.Padding.symmetric(vertical=4, horizontal=6), border_radius=6, ink=True,
                on_click=lambda e, it=item: self.show(it), tooltip="Click to enlarge",
                content=ft.Row(vertical_alignment=ft.CrossAxisAlignment.CENTER, controls=[
                    box,
                    ft.Container(thumb, width=56, height=56, border_radius=4,
                                 clip_behavior=ft.ClipBehavior.ANTI_ALIAS, alignment=ft.Alignment.CENTER,
                                 bgcolor=ft.Colors.SURFACE_CONTAINER_HIGHEST),
                    ft.Column(spacing=0, expand=True, controls=[
                        ft.Text(item.name, weight=ft.FontWeight.W_500, no_wrap=True,
                                overflow=ft.TextOverflow.ELLIPSIS),
                        ft.Text(item.cover_match, size=12, color=ft.Colors.ON_SURFACE_VARIANT, no_wrap=True,
                                overflow=ft.TextOverflow.ELLIPSIS),
                        ft.Text(f"{n}% certain", size=12, color=color),
                    ]),
                ]),
            ))
        self.preview_image = ft.Container(width=self.PREVIEW, height=self.PREVIEW, border_radius=6,
                                          bgcolor=ft.Colors.SURFACE_CONTAINER_HIGHEST,
                                          clip_behavior=ft.ClipBehavior.ANTI_ALIAS, alignment=ft.Alignment.CENTER)
        self.preview_name = ft.Text(weight=ft.FontWeight.W_500, width=self.PREVIEW)
        self.preview_match = ft.Text(size=12, color=ft.Colors.ON_SURFACE_VARIANT, width=self.PREVIEW)
        self.confirm = ft.FilledButton(icon=ft.Icons.PLAY_ARROW, on_click=self.on_confirm)
        self.dialog = ft.AlertDialog(
            modal=True,
            title=ft.Column(tight=True, spacing=2, controls=[
                ft.Text("Cover report"),
                ft.Text(f"{len(items)} cover(s) found online for files without cover art. Untick the ones "
                        "that should stay missing; click a line to see the cover in large.",
                        size=13, color=ft.Colors.ON_SURFACE_VARIANT),
            ]),
            content=ft.Row(width=860, height=440, spacing=20, vertical_alignment=ft.CrossAxisAlignment.START,
                           controls=[
                ft.Container(ft.ListView(rows, spacing=2), expand=True, bgcolor=TK_BACKGROUND,
                             border_radius=6, padding=4),
                ft.Column(width=self.PREVIEW, spacing=6,
                          controls=[self.preview_image, self.preview_name, self.preview_match]),
            ]),
            actions=[
                ft.TextButton("Select all", on_click=lambda e: self.select(True)),
                ft.TextButton("Select none", on_click=lambda e: self.select(False)),
                ft.TextButton("Pause the queue", icon=ft.Icons.PAUSE, on_click=self.on_pause,
                              tooltip="Close the report and pause; it shows again when you resume"),
                self.confirm,
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )
        self.update_confirm()
        self.show(items[0], update=False)

    def show(self, item: bq.QueueItem, update: bool = True) -> None:
        large = bq.large_cover_path(item.cover_thumb) if item.cover_thumb else None
        path = large if large and large.exists() else (Path(item.cover_thumb) if item.cover_thumb else None)
        self.preview_image.content = (ft.Image(src=path.read_bytes(), width=self.PREVIEW, height=self.PREVIEW,
                                               fit=ft.BoxFit.CONTAIN)
                                      if path and path.exists() else ft.Icon(ft.Icons.IMAGE, size=48))
        self.preview_name.value = f"Your file: {item.name}"
        self.preview_match.value = f"Found: {item.cover_match}  ·  {item.cover_certainty}% certain"
        if update:
            self.app.page.update()

    def update_confirm(self) -> None:
        n = sum(1 for b in self.boxes.values() if b.value)
        self.confirm.content = f"Add {n} cover(s) and start" if n else "Add no cover and start"

    def on_change(self, e) -> None:
        self.update_confirm()
        self.app.page.update()

    def select(self, value: bool) -> None:
        for box in self.boxes.values():
            box.value = value
        self.on_change(None)

    def on_confirm(self, e) -> None:
        choices = {item_id: bool(box.value) for item_id, box in self.boxes.items()}
        self.app.close_report()
        self.app.worker.submit_report(choices)

    def on_pause(self, e) -> None:
        self.app.close_report()
        self.app.worker.pause()


class StemsApp:
    def __init__(self, page: ft.Page):
        self.page = page
        self.settings = bq.Settings.load()
        self.store = bq.QueueStore()
        self.worker = bq.BatchWorker(self.store, lambda: self.settings)
        self.tools: cs.ToolStatus | None = None
        self.rows: dict[str, QueueRow] = {}
        self.shown_version = -1
        self.shown_log = 0
        self.closing = False
        self.seen_finished_runs = self.worker.finished_runs
        self.report: CoverReport | None = None  # open cover report, if any
        self.shutdown_cancelled = False
        self.file_picker = ft.FilePicker()

        page.title = bq.APP_NAME
        if ICON.exists():
            page.window.icon = str(ICON)
        page.window.width, page.window.height = 1000, 760
        page.window.min_width, page.window.min_height = 760, 500
        page.window.prevent_close = True
        page.window.on_event = self.on_window_event
        page.padding = 0
        page.theme = page.dark_theme = traktor_theme()
        page.theme_mode = ft.ThemeMode.DARK
        page.bgcolor = TK_BACKGROUND

        separation_tab, cover_tab = self.build_settings_tabs()
        page.add(ft.Tabs(
            length=3,
            expand=True,
            content=ft.Column(expand=True, spacing=0, controls=[
                ft.Container(bgcolor=TK_PANEL, content=ft.Column(
                    spacing=0, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, controls=[
                        self.build_logo(),
                        ft.TabBar(
                            tabs=[ft.Tab(label="Queue", icon=ft.Icons.QUEUE_MUSIC),
                                  ft.Tab(label="Stem Separation", icon=ft.Icons.GRAPHIC_EQ),
                                  ft.Tab(label="Cover Art", icon=ft.Icons.ALBUM)],
                            divider_color=TK_OUTLINE, unselected_label_color=TK_TEXT_DIM),
                    ])),
                ft.TabBarView(expand=True, controls=[self.build_queue_tab(), separation_tab, cover_tab]),
                self.build_tip_line(),
            ]),
        ))
        self.refresh(force=True)
        page.run_task(self.refresh_loop)
        page.run_task(self.check_codecs, True)
        page.run_task(asyncio.to_thread, self.store.fill_missing_durations)

    def build_logo(self) -> ft.Control:
        if LOGO.exists():
            logo = ft.Image(src=LOGO.read_bytes(), height=LOGO_HEIGHT, fit=ft.BoxFit.CONTAIN)
        else:
            logo = ft.Text(bq.APP_NAME, size=18, weight=ft.FontWeight.BOLD, color=TK_TEXT)
        # centred above the tabs
        return ft.Container(content=logo, alignment=ft.Alignment.CENTER,
                            padding=ft.Padding.only(top=12, bottom=2))

    def build_tip_line(self) -> ft.Control:
        """Bottom line: a clickable 'Leave me a tip!' link to Buy Me a Coffee."""
        # styled like Buy Me a Coffee's own buttons: dark cup on their yellow
        cup = (ft.Image(src=str(BMC_LOGO), height=18, fit=ft.BoxFit.CONTAIN) if BMC_LOGO.exists()
               else ft.Icon(ft.Icons.LOCAL_CAFE, size=18, color=BMC_DARK))
        link = ft.Container(
            content=ft.Row([cup, ft.Text("Leave me a tip!", size=13, weight=ft.FontWeight.W_600,
                                         color=BMC_DARK)],
                           spacing=6, tight=True),
            bgcolor=BMC_YELLOW, padding=ft.Padding.symmetric(horizontal=12, vertical=4),
            border_radius=8, ink=True, tooltip=TIP_URL, on_click=lambda e: webbrowser.open(TIP_URL))
        return ft.Container(bgcolor=TK_PANEL, border=ft.Border.only(top=ft.BorderSide(1, TK_OUTLINE)),
                            padding=ft.Padding.symmetric(vertical=5),
                            content=ft.Row([link], alignment=ft.MainAxisAlignment.CENTER))

    # --- Queue tab ------------------------------------------------------------------

    def build_queue_tab(self) -> ft.Control:
        self.add_folder_btn = ft.Button("Add folder", icon=ft.Icons.CREATE_NEW_FOLDER,
                                        on_click=self.on_add_folder,
                                        tooltip="Add every mp3 / flac / wav file of a folder and its sub-folders")
        self.add_files_btn = ft.Button("Add files", icon=ft.Icons.AUDIO_FILE, on_click=self.on_add_files,
                                       tooltip="Add mp3 / flac / wav files")
        self.start_btn = ft.FilledButton("Start", icon=ft.Icons.PLAY_ARROW, on_click=self.on_start_pause)
        self.retry_btn = ft.TextButton("Retry failed", icon=ft.Icons.REPLAY, on_click=self.on_retry,
                                       tooltip="Put the failed files back in the queue")
        self.clear_btn = ft.TextButton("Clear finished", icon=ft.Icons.CLEANING_SERVICES,
                                       on_click=self.on_clear,
                                       tooltip="Remove the done and skipped files from the list")
        self.clear_all_btn = ft.TextButton("Clear queue", icon=ft.Icons.DELETE_SWEEP, on_click=self.on_clear_all,
                                           tooltip="Remove every file from the queue (asks first).\n"
                                                   "Stem files already made are kept.")
        self.summary = ft.Text(expand=True)
        self.shutdown_switch = ft.Switch(label=f"Shut down the {COMPUTER} when the queue is finished", value=False,
                                         tooltip=TIP_SHUTDOWN)
        self.current = ft.Text(size=12, color=ft.Colors.ON_SURFACE_VARIANT, no_wrap=True,
                               overflow=ft.TextOverflow.ELLIPSIS)
        self.overall = ft.ProgressBar(value=0)
        self.list_view = ft.ListView(expand=True, spacing=0)
        self.empty_hint = ft.Container(
            expand=True, alignment=ft.Alignment.CENTER,
            content=ft.Text("The queue is empty: add a folder or files to get started.",
                            color=ft.Colors.ON_SURFACE_VARIANT),
        )
        self.log_view = ft.ListView(height=110, spacing=0, auto_scroll=True)
        return ft.Container(
            padding=16,
            content=ft.Column(expand=True, controls=[
                ft.Row([self.add_folder_btn, self.add_files_btn, ft.Container(width=16),
                        self.start_btn, ft.Container(expand=True), self.retry_btn, self.clear_btn,
                        self.clear_all_btn]),
                ft.Row([self.summary, self.shutdown_switch]),
                self.overall,
                self.current,
                ft.Container(ft.Stack([self.list_view, self.empty_hint], expand=True), expand=True,
                             bgcolor=TK_PANEL, border_radius=4, padding=4),
                ft.Text("LOG", size=11, weight=ft.FontWeight.W_600, color=TK_TEXT_DIM),
                ft.Container(self.log_view, bgcolor="#000000", border=ft.Border.all(1, TK_OUTLINE),
                             border_radius=4, padding=6),
            ]),
        )

    async def on_add_folder(self, e) -> None:
        path = await self.file_picker.get_directory_path(dialog_title="Add a folder to the queue")
        if path:
            await self.add_paths([Path(path)])

    async def on_add_files(self, e) -> None:
        files = await self.file_picker.pick_files(
            dialog_title="Add audio files to the queue", allow_multiple=True,
            file_type=ft.FilePickerFileType.CUSTOM, allowed_extensions=["mp3", "flac", "wav"])
        if files:
            await self.add_paths([Path(f.path) for f in files if f.path])

    async def add_paths(self, paths: list[Path]) -> None:
        added = await asyncio.to_thread(self.store.add_paths, paths, self.settings.keep_folder_structure)
        self.toast(f"{added} file(s) added to the queue" if added
                   else "No new mp3 / flac / wav file found (already queued files are ignored)")

    def on_start_pause(self, e) -> None:
        if self.worker.running:
            self.worker.pause()
        else:
            self.worker.start()

    def on_retry(self, e) -> None:
        self.store.retry_failed()

    def on_clear(self, e) -> None:
        self.store.clear_finished()

    def on_clear_all(self, e) -> None:
        _, items = self.store.snapshot()
        if not items:
            return
        busy = any(i.status == bq.PROCESSING for i in items)
        text = f"Remove all {len(items)} file(s) from the queue?"
        if busy:
            text += "\nThe file being processed is cancelled and processing stops."
        text += "\nStem files already made are kept; your music files are not touched."

        def confirm(e):
            self.page.pop_dialog()
            # Pause first: a worker that finds the queue empty would report it "finished"
            # (and could trigger the shutdown switch).
            self.worker.pause()
            if self.worker.current_id:
                self.worker.cancel(self.worker.current_id)
            self.store.clear_all()
            self.worker.log("Queue cleared")

        self.page.show_dialog(ft.AlertDialog(
            modal=True,
            title=ft.Text("Clear the queue"),
            content=ft.Text(text),
            actions=[ft.TextButton("Cancel", on_click=lambda e: self.page.pop_dialog()),
                     ft.FilledButton("Clear queue", icon=ft.Icons.DELETE_SWEEP, on_click=confirm)],
        ))

    def show_cover(self, item: bq.QueueItem) -> None:
        """Window with the cover art at 500 x 500."""
        import cover_lookup

        data = None
        large = bq.large_cover_path(item.cover_thumb)
        if large.exists():
            data = large.read_bytes()
        else:
            # files processed before the large copies existed: the cover embedded in the
            # stem file or in the source, else the thumbnail (enlarged)
            for path in [item.output, item.source]:
                if path and Path(path).exists():
                    data = cover_lookup.embedded_cover(Path(path))
                    if data:
                        break
            if not data:
                try:
                    data = Path(item.cover_thumb).read_bytes()
                except OSError:
                    return
        text, color, _ = cover_label(item)
        side = bq.LARGE_COVER_SIDE
        self.page.show_dialog(ft.AlertDialog(
            title=ft.Text(item.name, size=15, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS, width=side),
            content=ft.Column(tight=True, spacing=8, controls=[
                ft.Image(src=data, width=side, height=side, fit=ft.BoxFit.CONTAIN),
                ft.Text(text + (f" — {item.cover_match}" if item.cover_match else ""), size=12, color=color,
                        width=side),
            ]),
            actions=[ft.TextButton("Close", on_click=lambda e: self.page.pop_dialog())],
        ))

    def reveal_in_explorer(self, output: str) -> None:
        """Open Explorer on the stem file (selected), or on its folder."""
        path = Path(output)
        if MACOS:
            if path.exists() or path.parent.exists():
                subprocess.Popen(["open", "-R", str(path)] if path.exists() else ["open", str(path.parent)])
            else:
                self.toast(f"Not found: {path}")
        elif path.exists():
            subprocess.Popen(f'explorer /select,"{path}"')  # explorer wants the quotes after the comma
        elif path.parent.exists():
            os.startfile(path.parent)
        else:
            self.toast(f"Not found: {path}")

    # --- Cover report --------------------------------------------------------------------

    def update_report(self) -> None:
        """Open the cover report when the worker waits for it; close it when it no longer does."""
        if self.worker.awaiting_report and self.report is None:
            items = [i for i in (self.store.get(x) for x in self.worker.report_ids) if i]
            if items:
                self.report = CoverReport(self, items)
                self.page.show_dialog(self.report.dialog)
        elif not self.worker.awaiting_report and self.report is not None:
            self.close_report()

    def close_report(self) -> None:
        if self.report is not None:
            self.report = None
            self.page.pop_dialog()

    # --- Shutdown when the queue is finished ---------------------------------------------

    def check_queue_finished(self) -> None:
        """Called by refresh(): starts the shutdown countdown if the queue just ran out."""
        runs = self.worker.finished_runs
        if runs == self.seen_finished_runs:
            return
        self.seen_finished_runs = runs
        if self.shutdown_switch.value:
            self.shutdown_switch.value = False  # one shutdown per request
            self.page.run_task(self.shutdown_countdown)

    async def shutdown_countdown(self) -> None:
        self.shutdown_cancelled = False
        text = ft.Text()
        bar = ft.ProgressBar(value=1)

        def cancel(e):
            self.shutdown_cancelled = True
            self.page.pop_dialog()
            self.worker.log("Shutdown cancelled")

        async def now(e):
            self.shutdown_cancelled = True  # stops the countdown loop
            self.page.pop_dialog()
            await self.shut_down()

        self.page.show_dialog(ft.AlertDialog(
            modal=True,
            title=ft.Text("Queue finished"),
            content=ft.Column(tight=True, width=420, controls=[text, bar]),
            actions=[ft.TextButton("Cancel", on_click=cancel),
                     ft.FilledButton("Shut down now", icon=ft.Icons.POWER_SETTINGS_NEW, on_click=now)],
        ))
        for left in range(SHUTDOWN_DELAY, 0, -1):
            if self.shutdown_cancelled or self.closing:
                return
            text.value = f"The {COMPUTER} will shut down in {left} s."
            bar.value = left / SHUTDOWN_DELAY
            self.page.update()
            await asyncio.sleep(1)
        if not self.shutdown_cancelled and not self.closing:
            self.page.pop_dialog()
            await self.shut_down()

    async def shut_down(self) -> None:
        """Save everything, then ask Windows to shut down (programs get the usual chance to close)."""
        self.worker.log(f"Shutting down the {COMPUTER}")
        self.settings.save()
        self.store.save()
        if MACOS:
            # Normal shutdown, like the Apple menu (macOS asks once to let the app control System Events)
            try:
                subprocess.run(["osascript", "-e", 'tell application "System Events" to shut down'],
                               check=True, capture_output=True)
            except (OSError, subprocess.CalledProcessError) as ex:
                self.alert("Shutdown failed", f"macOS refused to shut down: {ex}")
            return
        try:
            subprocess.run(["shutdown", "/s", "/t", "0"], check=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.CalledProcessError) as ex:
            self.alert("Shutdown failed", f"Windows refused to shut down: {ex}")

    def remove_item(self, item_id: str) -> None:
        self.worker.cancel(item_id)
        self.store.remove(item_id)

    # --- Settings tab -----------------------------------------------------------------

    def build_settings_tabs(self) -> tuple[ft.Control, ft.Control]:
        """The Stem Separation and Cover Art tabs."""
        s = self.settings
        self.output_field = ft.TextField(value=s.output_dir, expand=True, dense=True,
                                         on_blur=self.on_output_changed, on_submit=self.on_output_changed)
        self.structure_switch = ft.Switch(label="Keep the folder structure of added folders",
                                          value=s.keep_folder_structure, tooltip=TIP_STRUCTURE,
                                          on_change=self.on_structure_changed)
        self.overwrite_group = ft.RadioGroup(
            value=s.overwrite, on_change=self.on_overwrite_changed,
            content=ft.Column(spacing=0, controls=[
                ft.Radio(value=bq.OVERWRITE_NEVER, label="Never (skip the track)", tooltip=TIP_NEVER),
                ft.Radio(value=bq.OVERWRITE_IF_BETTER, label="Only if the new file has higher quality settings",
                         tooltip=TIP_IF_BETTER),
                ft.Radio(value=bq.OVERWRITE_ALWAYS, label="Always", tooltip=TIP_ALWAYS),
            ]),
        )
        self.tvbr_slider = ft.Slider(min=0, max=len(bq.TVBR_LEVELS) - 1, divisions=len(bq.TVBR_LEVELS) - 1,
                                     value=bq.TVBR_LEVELS.index(s.tvbr), expand=True, tooltip=TIP_TVBR,
                                     on_change=self.on_tvbr_changing, on_change_end=self.on_tvbr_changed)
        self.tvbr_text = ft.Text(width=210)
        self.quality_group = ft.RadioGroup(
            value=str(s.quality), on_change=self.on_quality_changed,
            content=ft.Row([ft.Radio(value="0", label="0  fastest"),
                            ft.Radio(value="1", label="1  balanced"),
                            ft.Radio(value="2", label="2  best")]),
        )
        self.covers_switch = ft.Switch(label="Add missing cover art", value=s.add_missing_covers,
                                       tooltip=TIP_COVERS, on_change=self.on_covers_changed)
        self.cover_mode_group = ft.RadioGroup(
            value=s.cover_mode, on_change=self.on_cover_mode_changed,
            content=ft.Column(spacing=0, controls=[
                ft.Radio(value=bq.COVER_MODE_EXACT, label="Only add covers found with 100% certainty",
                         tooltip=TIP_COVER_EXACT),
                ft.Radio(value=bq.COVER_MODE_THRESHOLD, label="Add covers found with at least this certainty:",
                         tooltip=TIP_COVER_THRESHOLD),
            ]),
        )
        self.certainty_slider = ft.Slider(min=0, max=100, divisions=100, value=s.cover_min_certainty,
                                          label="{value}%", expand=True, tooltip=TIP_CERTAINTY,
                                          on_change=self.on_certainty_changing,
                                          on_change_end=self.on_certainty_changed)
        self.certainty_text = ft.Text(f"{s.cover_min_certainty}%", width=50)
        self.report_switch = ft.Switch(label="Create a report before adding covers", value=s.cover_report,
                                       tooltip=TIP_REPORT, on_change=self.on_report_changed)
        self.update_cover_controls()
        self.tools_text = ft.Text(selectable=True)
        self.install_btn = ft.Button("Install missing encoder", icon=ft.Icons.DOWNLOAD, visible=False,
                                     on_click=lambda e: self.page.run_task(self.offer_install))
        self.update_tvbr_text()
        separation = ft.Container(
            padding=24,
            content=ft.Column(scroll=ft.ScrollMode.AUTO, spacing=14, controls=[
                section_title("Output", TIP_OUTPUT),
                ft.Row([self.output_field,
                        ft.Button("Browse", icon=ft.Icons.FOLDER_OPEN, on_click=self.on_browse_output)]),
                ft.Row([self.structure_switch, info_icon(TIP_STRUCTURE)]),
                ft.Divider(),
                section_title("Existing stem files", TIP_OVERWRITE),
                self.overwrite_group,
                ft.Divider(),
                section_title("Encoding quality (Apple AAC)",
                              "Settings of the Apple AAC encoder used for the 5 tracks of the stem file.\n"
                              "Changes apply to files not processed yet."),
                ft.Row([ft.Text("TVBR level", width=130), info_icon(TIP_TVBR), self.tvbr_slider, self.tvbr_text]),
                ft.Row([ft.Text("Encoder quality", width=130), info_icon(TIP_QUALITY), self.quality_group]),
                ft.Divider(),
                section_title("Separation", TIP_MODELS),
                ft.Text("Vocals: Kim Mel-Band RoFormer  ·  Drums / bass / other: BS-RoFormer SW",
                        color=ft.Colors.ON_SURFACE_VARIANT),
                ft.Divider(),
                section_title("Encoder status",
                              "Apple's AAC encoder (built into macOS) and ffmpeg / ffprobe are needed."
                              if MACOS else
                              "qaac and Apple's AAC encoder (from Apple's iTunes installer) are needed,\n"
                              f"as well as ffmpeg / ffprobe on the PATH.\nqaac folder: {cs.QAAC_DIR}"),
                self.tools_text,
                ft.Row([ft.TextButton("Check again", icon=ft.Icons.REFRESH,
                                      on_click=lambda e: self.page.run_task(self.check_codecs, False)),
                        self.install_btn]),
            ]),
        )
        covers = ft.Container(
            padding=24,
            content=ft.Column(scroll=ft.ScrollMode.AUTO, spacing=14, controls=[
                section_title("Missing cover art", TIP_COVERS),
                ft.Text("When you start the queue, the cover art of every file is looked at first, "
                        "before any separation. Tracks that already have a cover keep it.",
                        color=ft.Colors.ON_SURFACE_VARIANT),
                ft.Row([self.covers_switch, info_icon(TIP_COVERS)]),
                ft.Container(padding=ft.Padding.only(left=24), content=ft.Column(spacing=4, controls=[
                    self.cover_mode_group,
                    ft.Row([ft.Container(width=24), info_icon(TIP_CERTAINTY),
                            self.certainty_slider, self.certainty_text]),
                ])),
                ft.Divider(),
                section_title("Cover report", TIP_REPORT),
                ft.Row([self.report_switch, info_icon(TIP_REPORT)]),
            ]),
        )
        return separation, covers

    def update_tvbr_text(self) -> None:
        level = bq.TVBR_LEVELS[int(self.tvbr_slider.value)]
        self.tvbr_text.value = f"TVBR {level}  (~{bq.TVBR_KBPS[level]} kbps)"
        self.tvbr_slider.label = self.tvbr_text.value

    def on_tvbr_changing(self, e) -> None:
        self.update_tvbr_text()
        self.page.update()

    def on_tvbr_changed(self, e) -> None:
        self.update_tvbr_text()
        self.settings.tvbr = bq.TVBR_LEVELS[int(self.tvbr_slider.value)]
        self.settings.save()

    def update_cover_controls(self) -> None:
        on = bool(self.covers_switch.value)
        self.cover_mode_group.disabled = not on
        self.report_switch.disabled = not on
        threshold = on and self.cover_mode_group.value == bq.COVER_MODE_THRESHOLD
        self.certainty_slider.disabled = not threshold
        self.certainty_text.color = None if threshold else ft.Colors.ON_SURFACE_VARIANT

    def on_report_changed(self, e) -> None:
        self.settings.cover_report = bool(self.report_switch.value)
        self.settings.save()

    def on_covers_changed(self, e) -> None:
        self.settings.add_missing_covers = bool(self.covers_switch.value)
        self.settings.save()
        self.update_cover_controls()
        self.page.update()

    def on_cover_mode_changed(self, e) -> None:
        self.settings.cover_mode = self.cover_mode_group.value
        self.settings.save()
        self.update_cover_controls()
        self.page.update()

    def on_certainty_changing(self, e) -> None:
        self.certainty_text.value = f"{int(self.certainty_slider.value)}%"
        self.page.update()

    def on_certainty_changed(self, e) -> None:
        self.settings.cover_min_certainty = int(self.certainty_slider.value)
        self.certainty_text.value = f"{self.settings.cover_min_certainty}%"
        self.settings.save()

    def on_quality_changed(self, e) -> None:
        self.settings.quality = int(self.quality_group.value)
        self.settings.save()

    def on_overwrite_changed(self, e) -> None:
        self.settings.overwrite = self.overwrite_group.value
        self.settings.save()

    def on_structure_changed(self, e) -> None:
        self.settings.keep_folder_structure = bool(self.structure_switch.value)
        self.settings.save()

    def on_output_changed(self, e) -> None:
        value = (self.output_field.value or "").strip()
        if value and value != self.settings.output_dir:
            self.settings.output_dir = value
            self.settings.save()

    async def on_browse_output(self, e) -> None:
        path = await self.file_picker.get_directory_path(
            dialog_title="Output folder for the stem files",
            initial_directory=existing_folder(self.settings.output_dir))
        if path:
            self.output_field.value = path
            self.on_output_changed(None)
            self.page.update()

    # --- Encoder check / install ------------------------------------------------------------

    async def check_codecs(self, offer: bool) -> None:
        self.tools = await asyncio.to_thread(cs.check_tools)
        t = self.tools
        if MACOS:
            self.tools_text.value = "\n".join([
                f"ffmpeg / ffprobe: {'found' if t.ffmpeg else 'NOT FOUND on the PATH'}",
                f"Apple AAC encoder: {'built into macOS (afconvert)' if t.apple_codec else 'NOT FOUND'}"])
            self.install_btn.visible = False
            self.refresh(force=True)
            if not t.ffmpeg:
                self.alert("ffmpeg not found",
                           "ffmpeg and ffprobe are needed to read the audio files and build the stem files, "
                           "but they were not found on the PATH. Install ffmpeg (for example with "
                           "'brew install ffmpeg'), then restart the app.")
            elif not t.apple_codec:
                self.alert("Encoder not found", t.detail)
            return
        lines = [f"ffmpeg / ffprobe: {'found' if t.ffmpeg else 'NOT FOUND on the PATH'}",
                 f"qaac: {'found' if t.qaac else 'not installed'}",
                 f"Apple AAC encoder: {'found' if t.apple_codec else 'not installed'}"]
        if t.qaac:
            lines.append(t.detail.splitlines()[0])
        self.tools_text.value = "\n".join(lines)
        self.install_btn.visible = not (t.qaac and t.apple_codec)
        self.refresh(force=True)
        if not t.ffmpeg:
            self.alert("ffmpeg not found",
                       "ffmpeg and ffprobe are needed to read the audio files and build the stem files, "
                       "but they were not found on the PATH. Install ffmpeg (for example with "
                       "'winget install Gyan.FFmpeg'), then restart the app.")
        elif offer and not (t.qaac and t.apple_codec):
            await self.offer_install()

    async def offer_install(self) -> None:
        t = self.tools
        missing = []
        if not t.qaac:
            missing.append("qaac (about 7 MB, from github.com/nu774/qaac)")
        if not t.apple_codec:
            missing.append("Apple's AAC encoder (extracted from Apple's iTunes installer: about 200 MB "
                           "downloaded from apple.com, 45 MB kept; iTunes itself is not installed)")
        status = ft.Text("")
        bar = ft.ProgressBar(value=0, visible=False)
        install = ft.FilledButton("Install")
        later = ft.TextButton("Not now")
        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("Encoder missing"),
            content=ft.Column(tight=True, width=520, controls=[
                ft.Text("The stem files are encoded with Apple's AAC encoder through qaac. Missing:"),
                *[ft.Text(f"•  {m}") for m in missing],
                ft.Text(f"Everything goes into {cs.QAAC_DIR}, no admin rights needed.",
                        size=12, color=ft.Colors.ON_SURFACE_VARIANT),
                bar, status,
            ]),
            actions=[later, install],
        )

        def progress(fraction, message):
            bar.value = fraction
            status.value = message
            self.page.run_task(self._update_async)

        async def do_install(e):
            install.disabled = later.disabled = True
            bar.visible = True
            self.page.update()
            try:
                self.tools = await asyncio.to_thread(cs.install_missing, t, progress)
            except Exception as ex:
                status.value = f"Installation failed: {ex}"
                status.color = ft.Colors.ERROR
                later.disabled = False
                later.content = "Close"
                self.page.update()
                return
            self.page.pop_dialog()
            await self.check_codecs(False)
            self.toast("Encoder installed" if self.tools.ready else
                       "Installation finished, but the encoder still isn't detected (see Settings)")

        install.on_click = do_install
        later.on_click = lambda e: self.page.pop_dialog()
        self.page.show_dialog(dialog)

    async def _update_async(self) -> None:
        self.page.update()

    # --- Refresh ---------------------------------------------------------------------------

    async def refresh_loop(self) -> None:
        while not self.closing:
            await asyncio.sleep(REFRESH_SECONDS)
            if self.closing:
                break
            try:
                self.refresh()
            except Exception as ex:  # never let the refresh loop die
                print("refresh error:", ex)

    def refresh(self, force: bool = False) -> None:
        version, items = self.store.snapshot()
        if version == self.shown_version and not force:
            return
        self.shown_version = version

        rows = []
        for item in items:
            row = self.rows.get(item.id)
            if row is None:
                row = self.rows[item.id] = QueueRow(self, item)
            else:
                row.set(item)
            rows.append(row.control)
        present = {i.id for i in items}
        for item_id in [k for k in self.rows if k not in present]:
            del self.rows[item_id]
        if [id(c) for c in self.list_view.controls] != [id(c) for c in rows]:
            self.list_view.controls = rows
        self.empty_hint.visible = not items

        counts = {s: 0 for s in STATUS_ICONS}
        for item in items:
            counts[item.status] += 1
        total = len(items)
        current = next((i for i in items if i.status == bq.PROCESSING), None)
        running, paused_mid_file = self.worker.running, current is not None and not self.worker.running
        self.overall.value, time_left = self.estimate(items, current, running)
        parts = [f"{total} file(s)", f"{counts[bq.DONE]} done"]
        if counts[bq.SKIPPED]:
            parts.append(f"{counts[bq.SKIPPED]} skipped")
        if counts[bq.FAILED]:
            parts.append(f"{counts[bq.FAILED]} failed")
        parts.append(f"{counts[bq.PENDING]} waiting")
        if time_left:
            parts.append(time_left)
        state = "Running" if running else ("Paused" if paused_mid_file or counts[bq.PENDING] else "Idle")
        self.summary.value = f"{state}  ·  " + "  ·  ".join(parts)
        phase = self.worker.cover_phase
        if self.worker.awaiting_report:
            self.current.value = "Waiting for your choice of covers (see the cover report)"
        elif phase:
            self.current.value = f"Looking for the cover art: {phase[0] + 1} / {phase[1]}  —  {phase[2]}"
        elif self.worker.loading:
            self.current.value = "Loading PyTorch and the separation models..."
        elif current:
            self.current.value = f"{current.name}  —  {current.message}  ({current.progress:.0%})"
        else:
            self.current.value = ""

        ready = self.tools is not None and self.tools.ready
        if running:
            self.start_btn.content, self.start_btn.icon = "Pause", ft.Icons.PAUSE
            self.start_btn.tooltip = "Pause now; the file in progress resumes where it stopped"
        else:
            self.start_btn.content = "Resume" if paused_mid_file else "Start"
            self.start_btn.icon = ft.Icons.PLAY_ARROW
            self.start_btn.tooltip = ("Process the queue" if ready else
                                      "The encoder is missing or still being checked (see Stem Separation)")
        self.start_btn.disabled = not running and (not ready or not (counts[bq.PENDING] or paused_mid_file))
        self.retry_btn.disabled = not counts[bq.FAILED]
        self.clear_btn.disabled = not (counts[bq.DONE] or counts[bq.SKIPPED])
        self.clear_all_btn.disabled = not items

        lines = list(self.worker.log_lines)
        if len(lines) != self.shown_log or (lines and self.log_view.controls
                                            and self.log_view.controls[-1].value != lines[-1]):
            self.log_view.controls = [ft.Text(line, size=11, font_family="Consolas", selectable=True)
                                      for line in lines[-200:]]
            self.shown_log = len(lines)
        self.check_queue_finished()
        self.update_report()
        self.page.update()

    def estimate(self, items: list[bq.QueueItem], current: bq.QueueItem | None,
                 running: bool) -> tuple[float, str]:
        """(overall progress 0..1, text of the time left).

        Both are weighted by the length of the tracks: processing time is roughly
        proportional to it. The speed of this PC is measured on the files processed.
        """
        known = [i.duration for i in items if i.duration > 0]
        average = sum(known) / len(known) if known else 240.0  # files whose length is unknown

        def length(item: bq.QueueItem) -> float:
            return item.duration or average

        total = sum(length(i) for i in items)
        if not total:
            return 0.0, ""
        current_done = length(current) * current.progress if current else 0.0
        done = sum(length(i) for i in items if i.status in bq.FINISHED) + current_done
        left = sum(length(i) for i in items if i.status == bq.PENDING) + (
            length(current) - current_done if current else 0.0)
        if left <= 0:
            return done / total, ""

        ratio = self.settings.seconds_per_audio_second
        started = self.worker.current_started
        if ratio <= 0 and running and current and started and current.progress > 0.05:
            ratio = (time.time() - started) / current_done  # first file ever: measure it live
        if ratio <= 0:
            return done / total, "estimating the time left..." if running else ""
        seconds = left * ratio
        amount = format_duration(seconds)
        if seconds >= 60:
            amount = "about " + amount
        if running:
            finish = time.strftime("%H:%M", time.localtime(time.time() + seconds))
            text = f"{amount} left (done around {finish})"
        else:
            text = f"{amount} of processing"
        return done / total, text

    # --- Misc ----------------------------------------------------------------------------------

    def toast(self, message: str) -> None:
        self.page.show_dialog(ft.SnackBar(ft.Text(message)))

    def alert(self, title: str, message: str) -> None:
        self.page.show_dialog(ft.AlertDialog(
            title=ft.Text(title), content=ft.Text(message),
            actions=[ft.TextButton("OK", on_click=lambda e: self.page.pop_dialog())]))

    async def on_window_event(self, e) -> None:
        if e.type == ft.WindowEventType.CLOSE:
            # The queue is saved after every change; the file in progress (if any) is
            # marked "processing" and goes back to "pending" at the next launch.
            self.closing = True
            self.settings.save()
            self.store.save()
            await self.page.window.destroy()
            # Don't wait for the worker thread (it may be in the middle of a GPU pass)
            os._exit(0)


def main(page: ft.Page) -> None:
    StemsApp(page)


if __name__ == "__main__":
    ft.run(main)
