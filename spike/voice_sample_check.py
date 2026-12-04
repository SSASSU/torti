r"""Ear-proxy for voice samples (spike/tts_style_compare.py): Whisper writes down each sample, so a
misread word shows ("USB" came back as "우셉"), and the pace is measured in syllables per second
(natural Korean talk is about 6-7; the robotic-sounding female voice was 4.4).

    .venv\Scripts\python spike\voice_sample_check.py [folder]   (default: data\voice_samples)
"""

from __future__ import annotations

import re
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from torti.stt import WhisperStt  # noqa: E402

# What the samples say, as spoken syllables (OLED = 올레드, USB = 유에스비).
SPOKEN = ("왔어 지난번에 선 떨어진 올레드 케이블부터 유에스비 뺀 상태로 다시 확인하고 만들어 보자 "
          "오케이 오늘 납땜 연습 잘했어 유에스비랑 인두 전원만 끄고 쉬어")
GAPS_S = 2 * 0.7  # silence the sample maker puts after the greeting and after the answer


def main() -> None:
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "data" / "voice_samples"
    syllables = len(re.findall(r"[가-힣]", SPOKEN))
    stt = WhisperStt()
    for path in sorted(folder.glob("[0-9]*.wav")):
        with wave.open(str(path)) as w:
            sr = w.getframerate()
            audio = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
        a16 = np.interp(np.arange(0, len(audio), sr / 16000), np.arange(len(audio)), audio).astype(np.float32)
        text = stt.transcribe(a16, prompt=None, raw=True).text
        print(f"{path.stem}: {syllables / (len(audio) / sr - GAPS_S):.1f} syllables/s | {text}")


if __name__ == "__main__":
    main()
