"""Keep a synthesized sentence to the sentence (numpy only; used by tts_worker, tested without torch).

Chatterbox sometimes keeps going after the sentence is over: about one in ten times the same
3-4 s sentence came out 8-23 s long (upstream as well), with silence, then murmur or the sentence
again. That also held up the next sentence while it was being made. And a normal sentence ends with
up to ~1.2 s of silence, which made the pauses between spoken sentences feel slow.

``token_budget`` caps the speech tokens from the text length, ``trim`` cuts the audio at the first
long silence once most of the sentence has been said, and shortens the trailing silence.
"""

from __future__ import annotations

import re

import numpy as np

SYLLABLES_PER_S = 7.0  # this voice, measured: 19 syllables in about 2.6 s
TOKENS_PER_S = 25  # Chatterbox speech tokens
FRAME_S = 0.05
QUIET_RMS = 0.015  # speech frames are above ~0.06; the murmur of a runaway is ~0.01-0.02
GAP_S = 0.5  # a pause this long after most of the sentence = the sentence is over
KEEP_S = 0.15  # silence kept after the last sound (no clipped endings)
MOSTLY = 0.7  # a long pause counts as the end only after this share of the expected length
FADE_S = 0.02

_SPOKEN = re.compile(r"[가-힣A-Za-z0-9]")


def expected_seconds(text: str) -> float:
    """Rough spoken length: one Hangul syllable (or letter/digit) is about 1/7 s."""
    return len(_SPOKEN.findall(text)) / SYLLABLES_PER_S


def token_budget(text: str) -> int:
    """Speech tokens allowed for ``text``: twice the expected length plus 1.5 s."""
    return int(TOKENS_PER_S * (1.5 + 2.0 * expected_seconds(text)))


def trim(audio: np.ndarray, sr: int, text: str) -> np.ndarray:
    n = max(1, int(sr * FRAME_S))
    frames = len(audio) // n
    if frames < 4:
        return audio
    rms = np.sqrt(np.mean(audio[: frames * n].reshape(frames, n) ** 2, axis=1))
    loud = rms >= QUIET_RMS
    if not loud.any():
        return audio
    end = int(np.nonzero(loud)[0][-1]) + 1  # frame after the last sound
    earliest = int(MOSTLY * expected_seconds(text) / FRAME_S)  # a pause before this is mid-sentence
    gap = int(GAP_S / FRAME_S)
    quiet_run = 0
    for i in range(frames):
        if loud[i]:
            quiet_run = 0
            continue
        quiet_run += 1
        start = i - quiet_run + 1
        if quiet_run >= gap and start >= earliest and loud[:start].any():
            end = min(end, start)
            break
    cut = min(len(audio), end * n + int(sr * KEEP_S))
    out = audio[:cut].copy()
    fade = min(len(out), int(sr * FADE_S))
    if fade:
        out[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=out.dtype)
    return out
