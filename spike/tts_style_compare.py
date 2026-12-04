r"""Why does the voice sound robotic? Same real Torti lines, several ways, for listening side by side,
plus a check by ear-proxy: each sample is transcribed by Whisper (main venv) for words and pace.
Runs in .venv-tts next to a running Torti (another ~3.3 GB of VRAM).

    .venv-tts\Scripts\python spike\tts_style_compare.py [out_dir]   (default: data\voice_samples)

Round 1 (2026-12-05, before the fixes): 1 지금 = the female voice (Heami's timbre) cut as Torti did
(a short "오케이," alone); 2 = each answer in one piece; 3 = exaggeration 0.7 + cfg_weight 0.3
(dropped the last sentence); 4/5 = the built-in male voice. Found: 4.4 syllables/s now vs 6.8 for
the male voice (natural talk is ~6-7), and every voice read "USB" as a word ("우셉", "우스브").
Round 2 (this file): text as Torti now prepares it (letter names, no short first piece), and female
references read faster by Heami (the clone copies the reference's pace).
"""

from __future__ import annotations

import sys
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import torti  # noqa: E402,F401 - keeps the model cache in the project folder

from torti.speech_text import first_chunk, spell_letters, spell_numbers  # noqa: E402
from torti.tts_worker import load  # noqa: E402
from torti.voice_trim import token_budget, trim  # noqa: E402
from torti.voices import reference_path  # noqa: E402

# A greeting and an answer Torti really said in the fightstick project (반말, 친근).
TURNS = [
    ["왔어? 지난번에 선 떨어진 OLED 케이블부터 USB 뺀 상태로 다시 확인하고 만들어 보자."],
    ["오케이, 오늘 납땜 연습 잘했어.", "USB랑 인두 전원만 끄고 쉬어."],
]
SAMPLES = Path(__file__).resolve().parents[1] / "data" / "voice_samples"
VARIANTS = [  # name, reference ("female" = Torti's, None = built-in male, or a wav), exaggeration, cfg_weight
    ("6_여성_고침", "female", 0.5, 0.5),
    ("7_여성_빠른참고", str(SAMPLES / "ref_heami_r2.wav"), 0.5, 0.5),
    ("8_여성_더빠른참고", str(SAMPLES / "ref_heami_r3.wav"), 0.5, 0.5),
    ("9_남성_고침", None, 0.5, 0.5),
]


def pieces(turn: list[str]) -> list[str]:
    """What tts_neural.say sends: numbers and capitals spelled, the turn's first sentence maybe split."""
    turn = [spell_letters(spell_numbers(s)) for s in turn]
    head, rest = first_chunk(turn[0])
    return [p for p in (head, rest) if p] + turn[1:]


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else SAMPLES
    out.mkdir(parents=True, exist_ok=True)
    t = time.perf_counter()
    model = load(steps=10, fast=True, graphs=False)
    print(f"model ready {time.perf_counter() - t:.1f}s", flush=True)
    for name, ref, ex, cfg in VARIANTS:
        if (out / f"{name}.wav").exists():
            continue  # made by an earlier run
        t = time.perf_counter()
        if ref:
            model.prepare_conditionals(str(reference_path("female")) if ref == "female" else ref, exaggeration=ex)
        else:
            model.conds = model.builtin_conds
        parts, cuts = [], []
        for turn in TURNS:
            for text in pieces(turn):
                model.t3.token_budget = token_budget(text)
                wav = model.generate(text, language_id="ko", exaggeration=ex, cfg_weight=cfg)
                parts.append(trim(wav.squeeze().detach().cpu().numpy().astype(np.float32), model.sr, text))
                cuts.append(text)
            parts.append(np.zeros(int(0.7 * model.sr), np.float32))  # between the greeting and the answer
        audio = np.concatenate(parts)
        path = out / f"{name}.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(model.sr)
            w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
        print(f"{path.name}: {len(audio) / model.sr:.1f}s of speech in {time.perf_counter() - t:.0f}s, pieces {cuts}",
              flush=True)


if __name__ == "__main__":
    main()
