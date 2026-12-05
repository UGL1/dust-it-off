# PyInstaller spec for "Dust It Off!" (Windows, one folder).
# Build with packaging/build.ps1 (or: uv run pyinstaller packaging/dust_it_off.spec --noconfirm)
#
# Output: dist/DustItOff/DustItOff.exe + dist/DustItOff/_internal/
#   _internal/assets/       logo, icon, Buy Me a Coffee cup
#   _internal/ffmpeg/       ffmpeg.exe + ffprobe.exe (taken from the PATH of the build machine)
#   _internal/flet_client/  the Flet window (flet.exe), found through FLET_VIEW_PATH
# Not bundled (downloaded at first use): qaac + Apple's AAC DLLs, the separation models.

import os
import shutil
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

import flet_cli.__pyinstaller.config as flet_hook_config
import flet_desktop
import flet_desktop.version

ROOT = Path(SPECPATH).parent
ICON = ROOT / "assets" / "icon.ico"

# The unpacked Flet client is bundled instead of the archive flet's hook would add
# (which is unpacked into ~/.flet at the first start)
flet_hook_config.client_files = []
client = Path.home() / ".flet" / "client" / f"flet-desktop-full-{flet_desktop.version.version}" / "flet"
if not (client / "flet.exe").exists():
    flet_desktop.ensure_client_cached()
assert (client / "flet.exe").exists(), f"Flet client not found in {client}"

ffmpeg_dir = Path(shutil.which("ffmpeg")).parent
assert (ffmpeg_dir / "ffprobe.exe").exists(), "ffmpeg and ffprobe must be on the PATH"

datas = [
    (str(ROOT / "assets" / name), "assets")
    for name in ("logo_wordmark.png", "icon.ico", "icon.png", "bmc-logo.svg")
]
datas += [(str(client), "flet_client")]
datas += collect_data_files("splifft")
for package in ("splifft", "torch", "torchaudio", "flet", "numpy", "mutagen", "pillow", "rich"):
    datas += copy_metadata(package)

binaries = [(str(ffmpeg_dir / exe), "ffmpeg") for exe in ("ffmpeg.exe", "ffprobe.exe")]

a = Analysis(
    [str(ROOT / "stems_app.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=collect_submodules("splifft") + ["make_traktor_stems", "cover_lookup"],
    excludes=["tkinter", "matplotlib", "IPython", "jupyter", "notebook", "pytest",
              "torch.utils.tensorboard", "tensorboard", "triton", "onnx", "torchcodec"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DustItOff",
    icon=str(ICON),
    version=str(ROOT / "packaging" / "version_info.txt"),
    console=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="DustItOff", upx=False)

# Give the Flet window's exe the app icon (shown in the taskbar)
from PyInstaller.utils.win32.icon import CopyIcons  # noqa: E402

CopyIcons(os.path.join(DISTPATH, "DustItOff", "_internal", "flet_client", "flet.exe"), str(ICON))
