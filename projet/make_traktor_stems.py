"""Build a Traktor stem file (.stem.mp4) from an audio file.

Pipeline:
  1. decode ORIGINAL_FILE_NAME (mp3 / flac / wav) with ffmpeg
  2. vocals       = Kim Mel-Band RoFormer          (splifft model "mel_roformer-kim-vocals")
  3. bass / drums / other = BS-RoFormer SW on (original - vocals)
                                                    (splifft model "bs_roformer-fruit-sw",
                                                     its guitar + piano stems go into "other")
  4. the residual (original - sum of the 4 stems) is spread over the 4 stems, per
     time-frequency bin, in proportion to each stem's energy, so that
     drums + bass + other + vocals == original, sample for sample (24-bit), before encoding
  5. master + 4 stems are encoded (Apple AAC via qaac by default) into one NI Stems MP4
  6. the original file's tags and cover art are copied into it

Not a CLI: set the constants below, then run  `uv run make_traktor_stems.py`.
Also used as a library by the batch app (stems_app.py).
Requires ffmpeg / ffprobe on the PATH.
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import types
import wave
from collections.abc import Callable
from pathlib import Path

MACOS = sys.platform == "darwin"
if MACOS:
    # Run the few operations the Apple GPU (mps) lacks on the CPU instead of failing.
    # Must be set before torch is imported.
    os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

import numpy as np  # noqa: E402
import torch  # noqa: E402
import torchaudio.functional as AF  # noqa: E402
from mutagen import File as MutagenFile  # noqa: E402
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm  # noqa: E402


def _stub_torchcodec() -> None:
    """splifft.io imports torchcodec at module level, only to read audio files.

    This program decodes audio with ffmpeg itself and hands splifft tensors, so
    torchcodec (which needs FFmpeg 4-7 shared DLLs on Windows) is replaced by a stub.
    """
    class AudioDecoder:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("torchcodec is stubbed out: audio is decoded with ffmpeg")

    decoders = types.ModuleType("torchcodec.decoders")
    decoders.AudioDecoder = AudioDecoder
    package = types.ModuleType("torchcodec")
    package.decoders = decoders
    sys.modules["torchcodec"] = package
    sys.modules["torchcodec.decoders"] = decoders


_stub_torchcodec()
from splifft.inference import ChunkProcessed, InferenceEngine, InferenceOutput  # noqa: E402

# --- Settings -----------------------------------------------------------------
ORIGINAL_FILE_NAME = Path("Arash, Hugel, Topic, Daecolm - I Adore You (Extended Mix).mp3")  # mp3, flac or wav
OUTPUT_DIR: Path | None = None  # None = next to the original file

VOCALS_MODEL_ID = "mel_roformer-kim-vocals"  # KimberleyJensen/Mel-Band-Roformer-Vocal-Model weights
INSTRUMENTAL_MODEL_ID = "bs_roformer-fruit-sw"  # bass, drums, other, vocals, guitar, piano
# Overlap between processing chunks: higher = fewer artifacts at chunk joins, slower
# (splifft default is 0.5).
OVERLAP_RATIO = 0.75
if torch.cuda.is_available():
    DEVICE = "cuda"
elif MACOS and torch.backends.mps.is_available():
    DEVICE = "mps"  # Apple Silicon GPU
else:
    DEVICE = "cpu"
# Audio codec of the 5 tracks:
#   "qaac"       Apple AAC via qaac (Traktor 4 on Windows only loads AAC stems)
#   "apple_aac"  Apple AAC via macOS's own encoder (afconvert), same settings as qaac (macOS only)
#   "ffmpeg_aac" ffmpeg's built-in AAC encoder, 320 kbps
#   "alac24" / "alac16"  lossless ALAC (NOT loaded by Traktor 4 on Windows)
CODEC = "apple_aac" if MACOS else "qaac"
APPLE_AAC_CODECS = ("qaac", "apple_aac")  # both take QAAC_ARGS-style settings
AFCONVERT_EXE = "/usr/bin/afconvert"  # ships with macOS
QAAC_EXE = Path.home() / "AppData" / "Local" / "Programs" / "qaac" / "qaac64.exe"
# Apple AAC settings: "--tvbr 127" (true VBR, max quality; goes above 320 kbps where the
# music needs it) or "--cbr 320" (what NUO-STEMS uses). Both load in Traktor 4.
# "--quality 2" = best encoder quality; "--no-delay" removes the encoder delay so the
# stems stay aligned with the original.
QAAC_ARGS = ["--tvbr", "127", "--quality", "2", "--no-delay"]
# Keep both models in GPU memory between runs. Off by default: reloading takes about a
# second, and with both models resident the vocals pass ran 4x slower on a 12 GB GPU.
KEEP_MODELS_LOADED = False
# ------------------------------------------------------------------------------

# progress(fraction 0..1, message). It may block (pause) or raise (cancel).
Progress = Callable[[float, str], None]

# Freeform MP4 tag (----:com.apple.iTunes:<name>) recording how the file was encoded,
# as JSON: {"codec": "qaac", "qaac_args": [...]}
ENCODING_TAG = "STEMS_ENCODING"

# Subprocesses are started without a console window (matters for the packaged GUI app)
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

_engines: dict[str, InferenceEngine] = {}

MODEL_SAMPLE_RATE = 44100
MIN_MODEL_SAMPLES = 30 * MODEL_SAMPLE_RATE  # shorter audio is padded with silence for the models
STEM_ORDER = ("drums", "bass", "other", "vocals")  # Traktor stem slots 1-4

# NI Stems metadata (stored in the moov/udta/stem box). Mastering DSP disabled so the
# stems play back exactly as encoded.
STEM_METADATA = {
    "mastering_dsp": {
        "compressor": {
            "enabled": False, "ratio": 3, "output_gain": 0.5, "release": 0.300000011920929,
            "attack": 0.003000000026077032, "input_gain": 0.5, "threshold": 0,
            "hp_cutoff": 300, "dry_wet": 50,
        },
        "limiter": {
            "enabled": False, "release": 0.05000000074505806, "threshold": 0,
            "ceiling": -0.3499999940395355,
        },
    },
    # version 2 + offset, as in NUO-STEMS files that Traktor 4 loads (NI's original spec is version 1)
    "version": 2,
    "offset": 0,
    "stems": [
        {"color": "#009E73", "name": "Drums"},
        {"color": "#D55E00", "name": "Bass"},
        {"color": "#CC79A7", "name": "Other"},
        {"color": "#56B4E9", "name": "Vocals"},
    ],
}

INT24_SCALE = 2 ** 23
INT24_MAX = INT24_SCALE - 1


# --- 1. Decoding --------------------------------------------------------------

def probe_sample_rate(path: Path) -> int:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=sample_rate", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, creationflags=_NO_WINDOW,
    ).stdout
    return int(json.loads(out)["streams"][0]["sample_rate"])


def decode_audio(path: Path) -> tuple[torch.Tensor, int]:
    """Decode the first audio stream to float32 stereo at its native sample rate.

    Returns (2, samples) and the sample rate. 16/24-bit PCM sources are represented
    exactly in float32.
    """
    sample_rate = probe_sample_rate(path)
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0",
         "-ac", "2", "-f", "f32le", "-acodec", "pcm_f32le", "-"],
        check=True, capture_output=True, creationflags=_NO_WINDOW,
    ).stdout
    audio = np.frombuffer(raw, dtype="<f4").reshape(-1, 2).T.copy()
    return torch.from_numpy(audio), sample_rate


def resample(x: torch.Tensor, orig_sr: int, new_sr: int) -> torch.Tensor:
    if orig_sr == new_sr:
        return x
    return AF.resample(x, orig_sr, new_sr, lowpass_filter_width=64, rolloff=0.9475,
                       resampling_method="sinc_interp_kaiser", beta=14.769656459379492)


# --- 2-3. Separation ----------------------------------------------------------

def _console_chunk(model_id: str) -> Callable[[int, int], None]:
    def show(done: int, total: int) -> None:
        print(f"\r  {model_id}: chunk {done}/{total}", end="" if done < total else "\n", flush=True)
    return show


def _empty_gpu_cache() -> None:
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    elif DEVICE == "mps":
        torch.mps.empty_cache()


def free_models() -> None:
    """Release the models kept by KEEP_MODELS_LOADED."""
    _engines.clear()
    _empty_gpu_cache()


def run_model(model_id: str, audio: torch.Tensor,
              on_chunk: Callable[[int, int], None] | None = None) -> dict[str, torch.Tensor]:
    """Run a splifft registry model on (2, samples) float32 audio at 44.1 kHz.

    on_chunk(done, total) is called after each processed chunk.
    """
    on_chunk = on_chunk or _console_chunk(model_id)
    length = audio.shape[-1]
    if length < MIN_MODEL_SAMPLES:
        # The models process ~10 s chunks and fail on shorter audio: pad with silence
        audio = torch.nn.functional.pad(audio, (0, MIN_MODEL_SAMPLES - length))
    engine = _engines.get(model_id) or InferenceEngine.from_registry(
        model_id,
        model_device=DEVICE,
        io_device="cpu",
        overrides=(f"waveform_chunking.overlap_ratio={OVERLAP_RATIO}",),
    )
    try:
        result = None
        for event in engine.stream(audio):
            if isinstance(event, ChunkProcessed):
                on_chunk(event.batch_index, event.total_batches)
            elif isinstance(event, InferenceOutput):
                result = event
    finally:
        if KEEP_MODELS_LOADED:
            _engines[model_id] = engine
        else:
            del engine
            _empty_gpu_cache()
    assert result is not None
    return {name: stem.float().cpu()[..., :length] for name, stem in result.outputs.items()}


def separate(mix44: torch.Tensor, progress: Progress | None = None,
             start: float = 0.0, end: float = 1.0) -> dict[str, torch.Tensor]:
    """Return drums / bass / other / vocals at 44.1 kHz (before residual correction).

    progress, if given, goes from start to end over both models.
    """
    def chunk_progress(label: str, a: float, b: float):
        if progress is None:
            return None
        return lambda done, total: progress(a + (b - a) * done / max(total, 1),
                                            f"{label}: chunk {done}/{total}")

    mid = (start + end) / 2
    vocals = run_model(VOCALS_MODEL_ID, mix44,
                       chunk_progress("Separating vocals", start, mid))["vocals"]
    instrumental = mix44 - vocals
    inst = run_model(INSTRUMENTAL_MODEL_ID, instrumental,
                     chunk_progress("Separating drums / bass / other", mid, end))
    # The "vocals" this model still finds in the instrumental is left in the residual.
    other = inst["other"] + inst.get("guitar", 0) + inst.get("piano", 0)
    return {"drums": inst["drums"], "bass": inst["bass"], "other": other, "vocals": vocals}


# --- 4. Residual distribution -------------------------------------------------

def level_db(x: torch.Tensor, ref: torch.Tensor) -> float:
    """RMS level of x relative to ref, in dB."""
    return 20 * torch.log10(x.pow(2).mean().sqrt() / ref.pow(2).mean().sqrt() + 1e-12).item()


def distribute_residual(mix: torch.Tensor, stems: torch.Tensor,
                        n_fft: int = 4096, hop: int = 1024) -> torch.Tensor:
    """Add to each stem its share of (mix - sum(stems)) so the stems sum to mix.

    Each time-frequency bin of the residual goes to the stems in proportion to their
    energy in that bin (equal shares where every stem is silent).
    mix: (channels, samples); stems: (n_stems, channels, samples).
    """
    n_src, n_ch, length = stems.shape
    mix, stems = mix.to(DEVICE), stems.to(DEVICE)
    window = torch.hann_window(n_fft, device=DEVICE)

    def stft(x):
        return torch.stft(x, n_fft, hop, window=window, return_complex=True)

    spec_res = stft(mix - stems.sum(0))  # (channels, freqs, frames)
    power = stft(stems.reshape(-1, length)).abs().pow(2).reshape(n_src, n_ch, *spec_res.shape[1:])
    eps = 1e-10
    weights = (power + eps / n_src) / (power.sum(0, keepdim=True) + eps)  # sums to 1 per bin
    del power
    corrections = torch.istft(
        (weights * spec_res).reshape(-1, *spec_res.shape[1:]), n_fft, hop,
        window=window, length=length,
    ).reshape(n_src, n_ch, length)
    stems = stems + corrections
    # Remaining STFT/ISTFT round-off (tiny), shared equally
    stems = stems + (mix - stems.sum(0)) / n_src
    return stems.cpu()


# --- 5. Lossless packing ------------------------------------------------------

def to_int24(master: torch.Tensor, stems: torch.Tensor) -> tuple[np.ndarray, np.ndarray, float]:
    """Quantize to 24-bit integers so that sum(stems) == master exactly.

    If a stem (or a decoded lossy master) would exceed full scale, every track is
    lowered by the same gain, keeping the relationship exact. Returns the gain too.
    """
    master = master.double().numpy()
    stems = stems.double().numpy()
    master_peak = np.abs(master).max()
    stems_peak = np.abs(stems).max()
    # Stems keep a few LSB of margin for the rounding fix-up below.
    gain = min(1.0, INT24_MAX / INT24_SCALE / max(master_peak, 1e-12),
               (INT24_MAX - 4) / INT24_SCALE / max(stems_peak, 1e-12))
    master_i = np.round(master * gain * INT24_SCALE).astype(np.int64)
    stems_i = np.round(stems * gain * INT24_SCALE).astype(np.int64)
    # Integer rounding leftovers (a couple of LSB at most) go to the vocals stem.
    stems_i[STEM_ORDER.index("vocals")] += master_i - stems_i.sum(0)
    assert np.abs(stems_i).max() <= INT24_SCALE and np.abs(master_i).max() <= INT24_SCALE
    return master_i, stems_i, gain


# --- Apple AAC with macOS's encoder (afconvert) ------------------------------
# Apple's AAC-LC encoder starts its output with 2112 samples of priming. Like qaac's
# --no-delay, 960 samples are prepended so that the delay is exactly 3 frames
# (3 x 1024 = 960 + 2112), and those 3 frames are dropped: the stems start on the
# original's first sample without relying on an edit list (Traktor ignores them).
AAC_FRAME = 1024
APPLE_AAC_PRIMING = 2112
NO_DELAY_PAD = 3 * AAC_FRAME - APPLE_AAC_PRIMING  # 960
# qaac --quality 0..2 -> Apple's codec quality (kAudioConverterQuality Low / Medium / Max)
APPLE_QUALITY = {0: 32, 1: 64, 2: 127}


def afconvert_args(qaac_args: list[str]) -> list[str]:
    """afconvert options equivalent to qaac's --tvbr / --cvbr / --cbr / --abr and --quality."""
    def value(flag: str) -> int | None:
        return int(qaac_args[qaac_args.index(flag) + 1]) if flag in qaac_args else None

    quality = value("--quality")
    args = ["-q", str(APPLE_QUALITY.get(2 if quality is None else quality, 127))]
    if (tvbr := value("--tvbr")) is not None:
        return [*args, "-s", "3", "-u", "vbrq", str(tvbr)]  # 3 = true VBR
    strategies = {"--cbr": "0", "--abr": "1", "--cvbr": "2"}
    for flag, strategy in strategies.items():
        if (kbps := value(flag)) is not None:
            return [*args, "-s", strategy, "-b", str(kbps * 1000)]
    raise ValueError(f"unsupported encoder settings for afconvert: {qaac_args}")


def _drop_adts_frames(data: bytes, count: int) -> bytes:
    """The ADTS stream without its first `count` frames."""
    pos = 0
    for _ in range(count):
        if data[pos] != 0xFF or data[pos + 1] & 0xF0 != 0xF0:
            raise ValueError("afconvert output is not an ADTS stream")
        pos += ((data[pos + 3] & 0x03) << 11) | (data[pos + 4] << 3) | (data[pos + 5] >> 5)
    return data[pos:]


def encode_apple_aac(track: np.ndarray, sample_rate: int, out_aac: Path, qaac_args: list[str]) -> None:
    """Encode one int24 track (2, samples) to an ADTS .aac file with macOS's AAC encoder."""
    wav = out_aac.with_suffix(".wav")
    no_delay = "--no-delay" in qaac_args
    if no_delay:
        track = np.concatenate([np.zeros((2, NO_DELAY_PAD), dtype=track.dtype), track], axis=1)
    samples = track.T.astype("<i4").tobytes()
    # 24-bit little-endian PCM: the low 3 bytes of each int32
    pcm = np.frombuffer(samples, dtype=np.uint8).reshape(-1, 4)[:, :3].tobytes()
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(3)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    subprocess.run([AFCONVERT_EXE, "-f", "adts", "-d", "aac", *afconvert_args(qaac_args), str(wav), str(out_aac)],
                   check=True, capture_output=True)
    wav.unlink()
    if no_delay:
        out_aac.write_bytes(_drop_adts_frames(out_aac.read_bytes(), 3))


def encode_stem_file(tracks: list[np.ndarray], sample_rate: int, out_path: Path,
                     codec: str = CODEC, qaac_args: list[str] | None = None,
                     on_track: Callable[[int, int], None] | None = None) -> None:
    """Encode 5 int24 tracks (2, samples) into one MP4: master, then the 4 stems.

    codec: "qaac" (Apple AAC, encoded track by track then muxed), "apple_aac" (the same
    with macOS's encoder), "ffmpeg_aac",
    "alac24" or "alac16" (tracks rounded to 16 bits).
    on_track(done, total) is called before each track and once all are prepared.
    """
    qaac_args = QAAC_ARGS if qaac_args is None else qaac_args
    with tempfile.TemporaryDirectory() as tmp:
        cmd = ["ffmpeg", "-v", "error", "-y"]
        for i, track in enumerate(tracks):
            if on_track:
                on_track(i, len(tracks))
            raw = Path(tmp) / f"{i}.raw"
            if codec == "alac16":
                samples = np.clip(np.round(track / 256), -32768, 32767).T.astype("<i2")
                fmt = "s16le"
            else:
                # 24-bit values in the top bits of 32-bit words (exact)
                samples = (track.T.astype(np.int32) << 8).astype("<i4")
                fmt = "s32le"
            if codec == "apple_aac":
                aac = Path(tmp) / f"{i}.aac"
                encode_apple_aac(track, sample_rate, aac, qaac_args)
                cmd += ["-i", str(aac)]
                continue
            samples.tofile(raw)
            if codec == "qaac":
                m4a = Path(tmp) / f"{i}.m4a"
                subprocess.run(
                    [str(QAAC_EXE), "--silent", "--raw", "--raw-channels", "2",
                     "--raw-rate", str(sample_rate), "--raw-format", "S32L",
                     *qaac_args, "-o", str(m4a), str(raw)],
                    check=True, capture_output=True, creationflags=_NO_WINDOW,
                )
                raw.unlink()
                cmd += ["-i", str(m4a)]
            else:
                cmd += ["-f", fmt, "-ar", str(sample_rate), "-ac", "2", "-i", str(raw)]
        if on_track:
            on_track(len(tracks), len(tracks))
        for i in range(len(tracks)):
            cmd += ["-map", f"{i}:a"]
        cmd += {
            "qaac": ["-c:a", "copy"],
            "apple_aac": ["-c:a", "copy"],
            "ffmpeg_aac": ["-c:a", "aac", "-b:a", "320k"],
            "alac24": ["-c:a", "alac", "-sample_fmt", "s32p"],
            "alac16": ["-c:a", "alac", "-sample_fmt", "s16p"],
        }[codec]
        cmd += ["-map_metadata", "-1", "-use_editlist", "0", "-brand", "M4A "]
        for i in range(len(tracks)):
            # Only the master is the default track: plain players play just the mix
            cmd += [f"-disposition:a:{i}", "default" if i == 0 else "0"]
        cmd += ["-f", "mp4", str(out_path)]
        subprocess.run(cmd, check=True, capture_output=True, creationflags=_NO_WINDOW)


def _iter_boxes(data: bytes, start: int = 0, end: int | None = None):
    """Yield (offset, size, type) of the MP4 boxes in data[start:end]."""
    pos, end = start, len(data) if end is None else end
    while pos + 8 <= end:
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        if size == 1:
            size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
        elif size == 0:
            size = end - pos
        yield pos, size, kind.decode("latin-1")
        pos += size


_CONTAINERS = {"moov", "trak", "mdia", "minf", "stbl", "edts", "dinf"}


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _rebuild_moov(moov: bytes, metadata: dict) -> bytearray:
    """Return moov with the 'stem' box first in udta and NI-style track flags."""
    stem_box = _box(b"stem", json.dumps(metadata, separators=(",", ":")).encode("utf-8"))
    children = b""
    has_udta = False
    for pos, size, kind in _iter_boxes(moov, 8):
        box = moov[pos:pos + size]
        if kind == "udta":
            has_udta = True
            box = _box(b"udta", stem_box + b"".join(
                box[p:p + s] for p, s, k in _iter_boxes(box, 8) if k != "stem"))
        children += box
    if not has_udta:
        children += _box(b"udta", stem_box)
    new_moov = bytearray(_box(b"moov", children))

    # Track header flags as in NI / NUO-STEMS files: master "enabled" (1), stems 0
    track_index = 0
    for pos, size, kind in _iter_boxes(new_moov, 8):
        if kind == "trak":
            for p, s, k in _iter_boxes(new_moov, pos + 8, pos + size):
                if k == "tkhd":
                    new_moov[p + 9:p + 12] = (1 if track_index == 0 else 0).to_bytes(3, "big")
            track_index += 1
    return new_moov


def _shift_chunk_offsets(buf: bytearray, start: int, end: int, delta: int) -> None:
    """Add delta to every stco/co64 entry inside buf[start:end] (recursively)."""
    for pos, size, kind in _iter_boxes(buf, start, end):
        if kind in _CONTAINERS:
            _shift_chunk_offsets(buf, pos + 8, pos + size, delta)
        elif kind in ("stco", "co64"):
            count = struct.unpack(">I", buf[pos + 12:pos + 16])[0]
            width, fmt = (4, ">I") if kind == "stco" else (8, ">Q")
            for i in range(count):
                p = pos + 16 + i * width
                new = struct.unpack(fmt, buf[p:p + width])[0] + delta
                if kind == "stco" and new > 0xFFFFFFFF:
                    raise RuntimeError("file too large for 32-bit chunk offsets")
                buf[p:p + width] = struct.pack(fmt, new)


def finalize_layout(path: Path, metadata: dict) -> None:
    """Lay the MP4 out like the NI / NUO-STEMS files Traktor loads.

    ftyp, then moov (stem box first in udta, NI track flags), then mdat
    ("fast start": the index is at the beginning of the file).
    """
    data = path.read_bytes()
    top = list(_iter_boxes(data))
    kinds = [k for _, _, k in top]
    if kinds.count("mdat") != 1 or kinds[0] != "ftyp":
        raise RuntimeError(f"unexpected MP4 layout: {kinds}")
    boxes = {k: data[p:p + s] for p, s, k in top}
    old_mdat_pos = next(p for p, _, k in top if k == "mdat")

    moov = _rebuild_moov(boxes["moov"], metadata)
    new_mdat_pos = len(boxes["ftyp"]) + len(moov)
    _shift_chunk_offsets(moov, 8, len(moov), new_mdat_pos - old_mdat_pos)
    with open(path, "wb") as f:
        f.write(boxes["ftyp"])
        f.write(moov)
        f.write(boxes["mdat"])


# --- 6. Tags and cover art ----------------------------------------------------

# Source tag (ID3 frame id / Vorbis comment key, upper case) -> MP4 atom
_TEXT_ATOMS = {
    "TIT2": "\xa9nam", "TITLE": "\xa9nam",
    "TPE1": "\xa9ART", "ARTIST": "\xa9ART",
    "TALB": "\xa9alb", "ALBUM": "\xa9alb",
    "TPE2": "aART", "ALBUMARTIST": "aART", "ALBUM ARTIST": "aART",
    "TCOM": "\xa9wrt", "COMPOSER": "\xa9wrt",
    "TCON": "\xa9gen", "GENRE": "\xa9gen",
    "TDRC": "\xa9day", "TYER": "\xa9day", "DATE": "\xa9day", "YEAR": "\xa9day",
    "TIT1": "\xa9grp", "GROUPING": "\xa9grp",
    "TCOP": "cprt", "COPYRIGHT": "cprt",
    "TENC": "\xa9too", "ENCODEDBY": "\xa9too", "ENCODED-BY": "\xa9too",
    "TSOT": "sonm", "TITLESORT": "sonm",
    "TSOP": "soar", "ARTISTSORT": "soar",
    "TSOA": "soal", "ALBUMSORT": "soal",
    "TSO2": "soaa", "ALBUMARTISTSORT": "soaa",
    "TSOC": "soco", "COMPOSERSORT": "soco",
    "COMMENT": "\xa9cmt", "DESCRIPTION": "\xa9cmt",
    "LYRICS": "\xa9lyr", "UNSYNCEDLYRICS": "\xa9lyr",
}
# Source tag -> iTunes freeform atom name (----:com.apple.iTunes:<name>)
_FREEFORM = {
    "TPUB": "LABEL", "LABEL": "LABEL", "ORGANIZATION": "LABEL", "PUBLISHER": "LABEL",
    "TSRC": "ISRC", "ISRC": "ISRC",
    "TKEY": "initialkey", "INITIALKEY": "initialkey", "KEY": "initialkey",
    "TPE4": "REMIXER", "REMIXER": "REMIXER", "MIXARTIST": "REMIXER",
    "TPE3": "CONDUCTOR", "CONDUCTOR": "CONDUCTOR",
    "TEXT": "LYRICIST", "LYRICIST": "LYRICIST",
    "TMOO": "MOOD", "MOOD": "MOOD",
    "TMED": "MEDIA", "MEDIA": "MEDIA",
    "TLAN": "LANGUAGE", "LANGUAGE": "LANGUAGE",
    "CATALOGNUMBER": "CATALOGNUMBER",
    "BARCODE": "BARCODE",
}
_HANDLED_SPECIAL = {"TRCK", "TPOS", "TBPM", "TCMP", "TRACKNUMBER", "TRACKTOTAL", "TOTALTRACKS",
                    "DISCNUMBER", "DISCTOTAL", "TOTALDISCS", "BPM", "COMPILATION",
                    "METADATA_BLOCK_PICTURE", "COVERART"}


def _split_number(value: str) -> tuple[int, int]:
    """'3/12' -> (3, 12); '3' -> (3, 0)."""
    parts = str(value).split("/")
    num = int(parts[0]) if parts[0].strip().isdigit() else 0
    total = int(parts[1]) if len(parts) > 1 and parts[1].strip().isdigit() else 0
    return num, total


# RIFF LIST/INFO chunk ids (wav) -> Vorbis-style keys understood above
_RIFF_INFO = {
    b"INAM": "TITLE", b"IART": "ARTIST", b"IPRD": "ALBUM", b"IGNR": "GENRE",
    b"ICRD": "DATE", b"ICMT": "COMMENT", b"ITRK": "TRACKNUMBER", b"IPRT": "TRACKNUMBER",
    b"ICOP": "COPYRIGHT", b"ICMS": "LABEL",
}


def read_riff_info(path: Path) -> dict[str, list[str]]:
    """Read the LIST/INFO tags of a wav file (mutagen only reads its ID3 chunk)."""
    tags: dict[str, list[str]] = {}
    with open(path, "rb") as f:
        if f.read(12)[8:12] != b"WAVE":
            return tags
        while header := f.read(8):
            if len(header) < 8:
                break
            chunk_id, size = header[:4], struct.unpack("<I", header[4:])[0]
            if chunk_id == b"LIST" and size >= 4:
                body = f.read(size)
                if body[:4] == b"INFO":
                    pos = 4
                    while pos + 8 <= len(body):
                        sub_id, sub_size = body[pos:pos + 4], struct.unpack("<I", body[pos + 4:pos + 8])[0]
                        value = body[pos + 8:pos + 8 + sub_size].split(b"\x00")[0]
                        if sub_id in _RIFF_INFO and value.strip():
                            text = value.decode("utf-8", errors="replace").strip()
                            tags.setdefault(_RIFF_INFO[sub_id], []).append(text)
                        pos += 8 + sub_size + (sub_size & 1)
                f.seek(size & 1, 1)
            else:
                f.seek(size + (size & 1), 1)
    return tags


def read_source_tags(path: Path) -> tuple[dict[str, list[str]], list[tuple[bytes, str, int]]]:
    """Read tags as {UPPERCASE_KEY: [values]} and pictures as [(data, mime, picture_type)].

    ID3 (mp3, wav) frames are keyed by frame id (TXXX by their description, COMM and
    USLT as COMMENT / LYRICS); Vorbis comments (flac) and RIFF INFO (wav) by their name.
    """
    audio = MutagenFile(path)
    tags: dict[str, list[str]] = {}
    pictures: list[tuple[bytes, str, int]] = []
    if audio is not None:
        _read_mutagen_tags(audio, tags, pictures)
    if path.suffix.lower() in (".wav", ".wave"):
        # RIFF INFO only fills in what the ID3 chunk (if any) doesn't already provide
        def target(key):
            return _TEXT_ATOMS.get(key) or _FREEFORM.get(key) or {"TRCK": "TRACKNUMBER"}.get(key, key)
        present = {target(k) for k in tags}
        for key, values in read_riff_info(path).items():
            if target(key) not in present:
                tags[key] = values
    return tags, pictures


def _read_mutagen_tags(audio, tags: dict[str, list[str]],
                       pictures: list[tuple[bytes, str, int]]) -> None:
    for pic in getattr(audio, "pictures", []):  # FLAC picture blocks
        pictures.append((pic.data, pic.mime, pic.type))

    if audio.tags is None:
        return

    if hasattr(audio.tags, "getall"):  # ID3
        for frame in audio.tags.values():
            fid = frame.FrameID
            if fid == "APIC":
                pictures.append((frame.data, frame.mime, int(frame.type)))
            elif fid == "TXXX":
                tags.setdefault(frame.desc.upper(), []).extend(str(v) for v in frame.text)
            elif fid == "COMM":
                if frame.desc.lower() in ("", "comment", "description"):
                    tags.setdefault("COMMENT", []).extend(str(v) for v in frame.text)
            elif fid == "USLT":
                tags.setdefault("LYRICS", []).append(str(frame.text))
            elif fid.startswith("T") and hasattr(frame, "text"):
                tags.setdefault(fid, []).extend(str(v) for v in frame.text)
    else:  # Vorbis comments
        for key, value in audio.tags:
            tags.setdefault(key.upper(), []).append(value)


def write_mp4_tags(out_path: Path, tags: dict[str, list[str]],
                   pictures: list[tuple[bytes, str, int]],
                   extra_freeform: dict[str, str] | None = None) -> list[str]:
    """Write the tags and cover art into the MP4; returns warnings."""
    warnings = []
    mp4 = MP4(out_path)
    if mp4.tags is None:
        mp4.add_tags()
    mp4.tags.clear()

    for key, values in tags.items():
        values = [v for v in values if v.strip()]
        if not values:
            continue
        if key in _TEXT_ATOMS:
            atom = _TEXT_ATOMS[key]
            mp4.tags.setdefault(atom, [])
            mp4.tags[atom] += [v for v in values if v not in mp4.tags[atom]]
        elif key in _FREEFORM or (key not in _HANDLED_SPECIAL and len(key) > 4):
            # Known freeform names, plus any other custom text tag (TXXX / Vorbis)
            name = _FREEFORM.get(key, key)
            mp4.tags[f"----:com.apple.iTunes:{name}"] = [
                MP4FreeForm(v.encode("utf-8")) for v in values
            ]

    def first(*keys):
        for k in keys:
            if tags.get(k):
                return tags[k][0]
        return None

    track, track_total = _split_number(first("TRCK", "TRACKNUMBER") or "0")
    track_total = track_total or _split_number(first("TRACKTOTAL", "TOTALTRACKS") or "0")[0]
    if track or track_total:
        mp4.tags["trkn"] = [(track, track_total)]
    disc, disc_total = _split_number(first("TPOS", "DISCNUMBER") or "0")
    disc_total = disc_total or _split_number(first("DISCTOTAL", "TOTALDISCS") or "0")[0]
    if disc or disc_total:
        mp4.tags["disk"] = [(disc, disc_total)]
    if bpm := first("TBPM", "BPM"):
        try:
            mp4.tags["tmpo"] = [round(float(bpm))]
        except ValueError:
            pass
        # Keep the exact (possibly fractional) BPM too
        mp4.tags["----:com.apple.iTunes:BPM"] = [MP4FreeForm(bpm.encode("utf-8"))]
    if first("TCMP", "COMPILATION") in ("1", "true", "True"):
        mp4.tags["cpil"] = True

    covers = []
    # Front cover (picture type 3) first
    for data, mime, _ in sorted(pictures, key=lambda p: p[2] != 3):
        if "png" in mime.lower():
            covers.append(MP4Cover(data, imageformat=MP4Cover.FORMAT_PNG))
        elif "jp" in mime.lower():
            covers.append(MP4Cover(data, imageformat=MP4Cover.FORMAT_JPEG))
        else:
            warnings.append(f"cover art of type {mime!r} skipped (MP4 only supports JPEG/PNG)")
    if covers:
        mp4.tags["covr"] = covers
    for name, value in (extra_freeform or {}).items():
        mp4.tags[f"----:com.apple.iTunes:{name}"] = [MP4FreeForm(value.encode("utf-8"))]
    mp4.save()
    return warnings


def read_encoding_tag(path: Path) -> dict | None:
    """Return the ENCODING_TAG JSON of an existing stem file, or None if absent/unreadable."""
    try:
        values = (MP4(path).tags or {}).get(f"----:com.apple.iTunes:{ENCODING_TAG}")
        return json.loads(bytes(values[0]).decode("utf-8")) if values else None
    except Exception:
        return None


# --- Main ---------------------------------------------------------------------

def make_traktor_stems(original: Path, out_path: Path | None = None,
                       qaac_args: list[str] | None = None,
                       progress: Progress | None = None,
                       log: Callable[[str], None] = print,
                       fallback_cover: bytes | None = None) -> Path:
    """Build the stem file of `original`; returns its path.

    out_path: default <OUTPUT_DIR or original's folder>/<name>.stem.mp4.
    fallback_cover: JPEG/PNG cover art used only if the original has none.
    The file is written under a temporary name and renamed at the end, so an
    interrupted run never leaves a partial file at out_path.
    """
    t0 = time.time()
    qaac_args = QAAC_ARGS if qaac_args is None else list(qaac_args)
    if out_path is None:
        out_path = (OUTPUT_DIR or original.parent) / f"{original.stem}.stem.mp4"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    partial = out_path.with_name(out_path.name + ".partial")

    def step(fraction: float, message: str) -> None:
        if progress:
            progress(fraction, message)

    step(0.0, "Decoding")
    log(f"1. Decoding {original}")
    mix, sample_rate = decode_audio(original)
    log(f"   {sample_rate} Hz, {mix.shape[1] / sample_rate:.1f} s, separating on {DEVICE}")

    log("2-3. Separating")
    stems44 = separate(resample(mix, sample_rate, MODEL_SAMPLE_RATE),
                       progress, 0.02, 0.90)
    stems = torch.stack([
        resample(stems44[name], MODEL_SAMPLE_RATE, sample_rate)[:, :mix.shape[1]]
        for name in STEM_ORDER
    ])
    if stems.shape[-1] < mix.shape[1]:
        stems = torch.nn.functional.pad(stems, (0, mix.shape[1] - stems.shape[-1]))

    step(0.90, "Distributing the residual")
    log("4. Distributing the residual")
    log(f"   residual before: {level_db(mix - stems.sum(0), mix):.1f} dB")
    stems = distribute_residual(mix, stems)

    step(0.92, "Encoding")
    log(f"5. Encoding stem file ({CODEC} {' '.join(qaac_args) if CODEC in APPLE_AAC_CODECS else ''}) {out_path}")
    master_i, stems_i, gain = to_int24(mix, stems)
    if gain < 1.0:
        log(f"   Warning: a track exceeds full scale, all tracks lowered by "
            f"{20 * np.log10(gain):.2f} dB to avoid clipping")
    log(f"   sum of stems == master (24-bit): {bool((stems_i.sum(0) == master_i).all())}")
    track_names = ("master", *STEM_ORDER)
    try:
        encode_stem_file(
            [master_i, *stems_i], sample_rate, partial, qaac_args=qaac_args,
            on_track=lambda done, total: step(
                0.92 + 0.07 * done / total,
                f"Encoding {track_names[done]}" if done < total else "Packing"),
        )
        finalize_layout(partial, STEM_METADATA)

        step(0.99, "Copying tags and cover art")
        log("6. Copying tags and cover art")
        tags, pictures = read_source_tags(original)
        if not pictures and fallback_cover:
            mime = "image/png" if fallback_cover[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
            pictures = [(fallback_cover, mime, 3)]
        encoding = {"codec": CODEC, "qaac_args": qaac_args if CODEC in APPLE_AAC_CODECS else []}
        for warning in write_mp4_tags(partial, tags, pictures,
                                      {ENCODING_TAG: json.dumps(encoding)}):
            log(f"   Warning: {warning}")
        log(f"   {len(tags)} tags, {len(pictures)} picture(s)")
        os.replace(partial, out_path)
    finally:
        partial.unlink(missing_ok=True)

    step(1.0, "Done")
    log(f"Done in {time.time() - t0:.0f} s -> {out_path}")
    return out_path


if __name__ == "__main__":
    if not ORIGINAL_FILE_NAME.is_file():
        raise FileNotFoundError(f"ORIGINAL_FILE_NAME not found: {ORIGINAL_FILE_NAME.resolve()}")
    make_traktor_stems(ORIGINAL_FILE_NAME)
