"""Write the badge-scan chime the kiosk plays when a badge is claimed (EMORI_SCAN_ACK).

A soft rising two-tone, under 300 ms, made here from two sine waves (each with a quiet
second harmonic), so the repository holds no third-party audio and nothing in it can be
mistaken for speech. It says "got it" and nothing else: it is the same for every badge,
so it reveals nothing about who scanned.

Output:

    src/emori_adapter/hostapp/static/badge-ok.wav

Change a number here, run this again and commit both files: tests/test_scan_ack.py checks
the committed WAV is what this writes.
"""

from __future__ import annotations

import io
import math
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WAV_PATH = ROOT / "src" / "emori_adapter" / "hostapp" / "static" / "badge-ok.wav"

RATE = 22050            # the Piper voices' own rate
LENGTH_S = 0.28
PEAK = 0.30             # of full scale: a chime beside a voice, not over it
ATTACK_S = 0.006        # long enough that the onset does not click
DECAY_PER_S = 14.0      # exp(-14 t): a struck, fading tone rather than a beep
HARMONIC = 0.12         # second harmonic, for a little body on a small speaker
# (frequency Hz, start s, length s): G5, then D6 a fifth above while the first fades.
TONES = ((784.0, 0.000, 0.150), (1174.7, 0.095, 0.185))


def samples() -> list[float]:
    """The chime as floats in [-1, 1], one per sample."""

    count = int(round(RATE * LENGTH_S))
    out = [0.0] * count
    for freq, start, length in TONES:
        first = int(round(start * RATE))
        span = min(int(round(length * RATE)), count - first)
        for k in range(span):
            t = k / RATE
            attack = min(1.0, t / ATTACK_S)
            # The last 15 ms fade to exactly zero, so the tone never ends on a click.
            tail = min(1.0, (span - 1 - k) / (0.015 * RATE))
            envelope = attack * tail * math.exp(-DECAY_PER_S * t)
            wave_ = (math.sin(2 * math.pi * freq * t)
                     + HARMONIC * math.sin(4 * math.pi * freq * t))
            out[first + k] += envelope * wave_
    loudest = max(abs(v) for v in out) or 1.0
    return [v * PEAK / loudest for v in out]


def render() -> bytes:
    """The chime as a 16-bit mono PCM WAV file."""

    frames = b"".join(int(round(v * 32767)).to_bytes(2, "little", signed=True)
                      for v in samples())
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(frames)
    return buffer.getvalue()


def main() -> None:
    WAV_PATH.write_bytes(render())
    print(f"wrote {WAV_PATH.relative_to(ROOT)} ({LENGTH_S * 1000:.0f} ms)")


if __name__ == "__main__":
    main()
