"""Check the macOS AAC encoding (afconvert) of make_traktor_stems on this Mac.

Encodes 5 test tracks into a stem file like the app does, decodes each track back with
ffmpeg, and checks that every track is aligned with its source to the sample (the
encoder delay is removed, as qaac --no-delay does on Windows) and sounds like it.
Run from projet/:  uv run python packaging/macos/check_apple_aac.py
"""

import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import make_traktor_stems as mts  # noqa: E402

RATE = 44100
SECONDS = 8


def test_track(seed: int) -> np.ndarray:
    """(2, samples) int24: band-limited noise with a few clicks, about -12 dBFS."""
    rng = np.random.default_rng(seed)
    noise = rng.standard_normal((2, RATE * SECONDS))
    kernel = np.hanning(9) / np.hanning(9).sum()  # gentle low-pass, like music
    audio = np.stack([np.convolve(ch, kernel, mode="same") for ch in noise])
    audio *= 0.25 / np.abs(audio).max()
    for t in rng.integers(RATE, RATE * (SECONDS - 1), 5):
        audio[:, t:t + 32] += 0.5
    return np.round(np.clip(audio, -1, 1) * mts.INT24_MAX).astype(np.int64)


def decode(path: Path, index: int) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:a:{index}",
                          "-f", "f32le", "-ac", "2", "-"], check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype="<f4").reshape(-1, 2).T


def lag(reference: np.ndarray, decoded: np.ndarray, search: int = 4096) -> int:
    """Delay of decoded relative to reference, in samples (cross-correlation)."""
    ref = reference[0, RATE:3 * RATE]
    best, best_lag = -np.inf, 0
    for d in range(-search, search + 1):
        seg = decoded[0, RATE + d:3 * RATE + d]
        if len(seg) == len(ref) and (score := float(np.dot(ref, seg))) > best:
            best, best_lag = score, d
    return best_lag


def main() -> int:
    print(f"codec: {mts.CODEC}, afconvert args: {mts.afconvert_args(mts.QAAC_ARGS)}")
    tracks = [test_track(i) for i in range(5)]
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "test.stem.mp4"
        mts.encode_stem_file(tracks, RATE, out, codec="apple_aac", qaac_args=mts.QAAC_ARGS)
        mts.finalize_layout(out, mts.STEM_METADATA)
        print(f"stem file: {out.stat().st_size / 1e6:.1f} MB")
        for i, track in enumerate(tracks):
            source = track / mts.INT24_SCALE
            decoded = decode(out, i)
            d = lag(source, decoded)
            n = min(source.shape[1], decoded.shape[1])
            error = decoded[:, :n] - source[:, :n]
            snr = 10 * np.log10((source[:, :n] ** 2).sum() / max((error ** 2).sum(), 1e-20))
            good = d == 0 and decoded.shape[1] >= source.shape[1] and snr > 10
            ok &= good
            print(f"track {i}: lag {d} samples, {decoded.shape[1]} / {source.shape[1]} samples, "
                  f"SNR {snr:.1f} dB -> {'OK' if good else 'FAIL'}")
    print("all tracks aligned" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
