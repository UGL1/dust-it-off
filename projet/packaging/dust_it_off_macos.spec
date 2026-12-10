# PyInstaller spec for "Dust It Off!" (macOS, Apple Silicon, .app bundle).
# Build with packaging/build_macos.sh (or: uv run pyinstaller packaging/dust_it_off_macos.spec --noconfirm)
# The Windows package uses packaging/dust_it_off.spec, which this file doesn't change.
#
# Output: dist/Dust It Off.app
#   Contents/MacOS/DustItOff          the app (Python, torch... in Contents/Frameworks)
#   .../assets/                       logo, icon, Buy Me a Coffee cup
#   .../ffmpeg/                       ffmpeg + ffprobe (FFMPEG_DIR, or the build machine's PATH):
#                                     use static builds, a Homebrew ffmpeg needs its dylibs
#   .../flet_desktop/app/             the Flet window (an archive, renamed "Dust It Off" and given
#                                     the app icon), unpacked into ~/.flet/client at the first start
# Not bundled (downloaded at first use): the separation models. The AAC encoder is macOS's own.

import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from PyInstaller.config import CONF
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

import flet_cli.__pyinstaller.config as flet_hook_config
from flet_cli.__pyinstaller.macos_utils import (
    sign_app_bundle,
    update_flet_view_icon,
    update_flet_view_version_info,
)
from flet_cli.__pyinstaller.utils import copy_flet_bin, get_client_archive_name, stage_client_archive

assert sys.platform == "darwin", "this spec builds the macOS package; use dust_it_off.spec on Windows"

ROOT = Path(SPECPATH).parent
ICON = ROOT / "assets" / "icon.png"  # PyInstaller turns it into an .icns (needs Pillow)
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
APP_NAME = "Dust It Off"
BUNDLE_ID = "io.github.ugl1.dustitoff"

# The Flet window, customised like `flet pack` does it: app name and icon in the Dock
client_tmp = copy_flet_bin()
assert client_tmp, "Flet client not found"
(client_name,) = os.listdir(client_tmp)
client = os.path.join(client_tmp, client_name)
update_flet_view_icon(client, str(ICON))
client = update_flet_view_version_info(client, BUNDLE_ID, APP_NAME, VERSION, None)
sign_app_bundle(client)  # ad hoc; build_macos.sh signs it again with a Developer ID if there is one
if os.environ.get("MACOS_SIGN_IDENTITY"):
    subprocess.run(["codesign", "--force", "--deep", "--options", "runtime", "--timestamp",
                    "-s", os.environ["MACOS_SIGN_IDENTITY"], client], check=True)
flet_hook_config.client_files = stage_client_archive(
    client, os.path.basename(client), get_client_archive_name(client),
    os.path.join(CONF["workpath"], "flet-client"))
shutil.rmtree(client_tmp, ignore_errors=True)

ffmpeg_dir = Path(os.environ.get("FFMPEG_DIR") or Path(shutil.which("ffmpeg") or "/nonexistent").parent)
assert (ffmpeg_dir / "ffmpeg").exists() and (ffmpeg_dir / "ffprobe").exists(), \
    "ffmpeg and ffprobe must be in FFMPEG_DIR or on the PATH"

datas = [
    (str(ROOT / "assets" / name), "assets")
    for name in ("logo_wordmark.png", "icon.ico", "icon.png", "bmc-logo.svg")
]
datas += collect_data_files("splifft")
for package in ("splifft", "torch", "torchaudio", "flet", "numpy", "mutagen", "pillow", "rich"):
    datas += copy_metadata(package)

binaries = [(str(ffmpeg_dir / exe), "ffmpeg") for exe in ("ffmpeg", "ffprobe")]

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
    console=False,
    upx=False,
    target_arch="arm64",
)
coll = COLLECT(exe, a.binaries, a.datas, name="DustItOff", upx=False)
app = BUNDLE(
    coll,
    name=f"{APP_NAME}.app",
    icon=str(ICON),
    bundle_identifier=BUNDLE_ID,
    version=VERSION,
    info_plist={
        "CFBundleDisplayName": APP_NAME,
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "LSMinimumSystemVersion": "12.3",  # first macOS with PyTorch's Apple GPU (mps) support
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": "GPL-3.0-or-later",
        # "Shut down the Mac when the queue is finished" goes through System Events
        "NSAppleEventsUsageDescription": "Dust It Off! asks macOS to shut down when the queue is finished.",
    },
)
