"""Check for, and install, the external encoders the stem pipeline needs.

- ffmpeg / ffprobe: must be on the PATH (only checked here).
- qaac: Apple AAC command-line front end, downloaded from its official GitHub releases
  (SHA256-checked) into QAAC_DIR.
- Apple's AAC encoder (CoreAudioToolbox and its dependencies): Apple only ships it
  inside the iTunes installer. It is downloaded from Apple and only the DLLs qaac
  needs are extracted into QAAC_DIR/QTfiles64, where qaac looks for them first.
  Nothing is installed system-wide and no admin rights are needed.

On macOS, Apple's AAC encoder is part of the system and is used through afconvert
(/usr/bin/afconvert): there is nothing to install, only ffmpeg / ffprobe are checked.
"""

from __future__ import annotations

import hashlib
import json
import mmap
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

QAAC_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "Programs" / "qaac"
QAAC_EXE = QAAC_DIR / "qaac64.exe"

QAAC_RELEASE_API = "https://api.github.com/repos/nu774/qaac/releases/latest"
ITUNES_URL = "https://www.apple.com/itunes/download/win64"  # redirects to the current iTunes64Setup.exe

# DLLs qaac needs from Apple's package (glob patterns), plus the VC++ runtime shipped with them
APPLE_DLLS = ("ASL.dll", "CoreAudioToolbox.dll", "CoreFoundation.dll", "icudt*.dll",
              "libdispatch.dll", "libicu*.dll", "objc.dll",
              "msvcp140*.dll", "vcruntime140*.dll", "concrt140.dll")

MACOS = sys.platform == "darwin"
AFCONVERT_EXE = Path("/usr/bin/afconvert")

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_USER_AGENT = "stems-batch-app"

# progress(fraction 0..1 or None if unknown, message)
Progress = Callable[[float | None, str], None]


@dataclass
class ToolStatus:
    ffmpeg: bool
    qaac: bool
    apple_codec: bool
    detail: str  # qaac --check output, or the reason it failed

    @property
    def ready(self) -> bool:
        return self.ffmpeg and self.qaac and self.apple_codec


def check_tools(qaac_exe: Path = QAAC_EXE) -> ToolStatus:
    ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    if MACOS:  # qaac isn't used: "qaac" and "apple_codec" both mean afconvert is there
        found = AFCONVERT_EXE.is_file()
        return ToolStatus(ffmpeg, found, found,
                          "macOS AAC encoder (afconvert)" if found else f"{AFCONVERT_EXE} not found")
    if not qaac_exe.is_file():
        return ToolStatus(ffmpeg, False, False, f"{qaac_exe} not found")
    try:
        out = subprocess.run([str(qaac_exe), "--check"], capture_output=True, text=True,
                             timeout=30, creationflags=_NO_WINDOW)
        detail = (out.stdout + out.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return ToolStatus(ffmpeg, False, False, str(e))
    # "qaac 3.07, CoreAudioToolbox 7.10.9.0" when Apple's encoder is found
    return ToolStatus(ffmpeg, True, "CoreAudioToolbox" in detail, detail)


# --- Downloads ----------------------------------------------------------------

def _download(url: str, dest: Path, progress: Progress, label: str) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response, open(dest, "wb") as f:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        while chunk := response.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            progress(done / total if total else None,
                     f"{label}: {done / 1e6:.0f}" + (f" / {total / 1e6:.0f} MB" if total else " MB"))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


# --- qaac ---------------------------------------------------------------------

def install_qaac(progress: Progress, dest: Path = QAAC_DIR) -> None:
    """Download the latest qaac release and put its 64-bit files in dest."""
    progress(None, "Looking up the latest qaac release")
    request = urllib.request.Request(QAAC_RELEASE_API, headers={
        "User-Agent": _USER_AGENT, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        release = json.load(response)
    asset = next(a for a in release["assets"] if re.fullmatch(r"qaac_[\d.]+\.zip", a["name"]))

    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / asset["name"]
        _download(asset["browser_download_url"], archive, progress, f"Downloading {asset['name']}")
        expected = (asset.get("digest") or "").removeprefix("sha256:")
        if expected and _sha256(archive) != expected.lower():
            raise RuntimeError(f"{asset['name']}: SHA256 mismatch, download rejected")
        progress(None, "Extracting qaac")
        dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive) as z:
            for name in z.namelist():
                parts = Path(name).parts
                # qaac_X.YY/x64/<file>
                if len(parts) == 3 and parts[1] == "x64" and not name.endswith("/"):
                    (dest / parts[2]).write_bytes(z.read(name))
    if not (dest / "qaac64.exe").is_file():
        raise RuntimeError("qaac64.exe not found in the qaac archive")


# --- Apple AAC encoder ----------------------------------------------------------

def _extract_cabinets(exe: Path, out_dir: Path) -> list[Path]:
    """Write out the Microsoft cabinets (MSCF) embedded in the iTunes installer."""
    cabs = []
    with open(exe, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        for m in re.finditer(rb"MSCF\x00\x00\x00\x00", data):
            start = m.start()
            size = struct.unpack("<I", data[start + 8:start + 12])[0]
            if 0 < size <= len(data) - start:
                cab = out_dir / f"embedded_{start}.cab"
                cab.write_bytes(data[start:start + size])
                cabs.append(cab)
    return cabs


def install_apple_codec(progress: Progress, dest: Path = QAAC_DIR) -> None:
    """Extract Apple's AAC encoder DLLs from the iTunes installer into dest/QTfiles64."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        setup = tmp / "iTunes64Setup.exe"
        _download(ITUNES_URL, setup, progress, "Downloading Apple's iTunes installer")

        progress(None, "Extracting the installer packages")
        msi_dir = tmp / "msi"
        msi_dir.mkdir()
        for cab in _extract_cabinets(setup, tmp):
            # expand.exe ships with Windows; only the .msi packages are needed
            subprocess.run(["expand.exe", str(cab), "-F:*.msi", str(msi_dir)],
                           check=True, capture_output=True, creationflags=_NO_WINDOW)
            cab.unlink()
        setup.unlink()
        # Recent installers: everything is in iTunes64.msi. Older ones: AppleApplicationSupport64.msi
        msis = sorted(msi_dir.glob("*.msi"),
                      key=lambda p: (not p.name.lower().startswith("appleapplicationsupport"),
                                     not p.name.lower().startswith("itunes")))
        if not msis:
            raise RuntimeError("no .msi package found in the iTunes installer")

        source = None
        for msi in msis:
            progress(None, f"Unpacking {msi.name} (nothing is installed)")
            admin = tmp / f"admin_{msi.stem}"
            # Administrative install = plain extraction of the package's files, no admin rights
            result = subprocess.run(
                ["msiexec.exe", "/a", str(msi), "/qn", f"TARGETDIR={admin}"],
                capture_output=True, creationflags=_NO_WINDOW)
            if result.returncode != 0:
                continue
            source = next((p.parent for p in admin.rglob("CoreAudioToolbox.dll")), None)
            if source:
                break
        if source is None:
            raise RuntimeError("CoreAudioToolbox.dll not found in Apple's packages")

        progress(None, "Copying Apple's AAC encoder")
        target = dest / "QTfiles64"
        target.mkdir(parents=True, exist_ok=True)
        for pattern in APPLE_DLLS:
            for dll in source.glob(pattern):
                shutil.copy2(dll, target / dll.name)


def install_missing(status: ToolStatus, progress: Progress, dest: Path = QAAC_DIR) -> ToolStatus:
    """Install qaac and/or Apple's encoder if missing; returns the new status."""
    if MACOS:
        raise RuntimeError("Apple's AAC encoder is part of macOS: there is nothing to install")
    if not status.qaac:
        install_qaac(progress, dest)
    if not check_tools(dest / "qaac64.exe").apple_codec:
        install_apple_codec(progress, dest)
    progress(1.0, "Checking")
    return check_tools(dest / "qaac64.exe")
