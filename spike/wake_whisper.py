r"""Wake word candidate for the M0 comparison (FR-04): no extra engine, the STT model Torti already
loads transcribes the start of each speech segment, and the segment counts as addressed to Torti when
the text begins with the name ("토르티, 이거 뭐야" / "헤이 토르티").

Positives: Windows SAPI (Heami) says the wake word alone and before a question, at several speaking
rates, clean and mixed with fan-like noise. Negatives: the real recorded questions in the history
folder (none was said with the wake word), which also shows how often Whisper invents the name.
Run it with and without the vocabulary prompt, which contains the name and may pull it in.

    .venv\Scripts\python spike\wake_whisper.py [--seconds 1.5] [--history DIR] [--out DIR]
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from torti.stt import DEFAULT_PROMPT, WhisperStt  # noqa: E402

PHRASES = ["토르티", "헤이 토르티", "토르티야", "토르티, 이거 뭐야?", "헤이 토르티, 이 저항 몇 옴이야?",
           "토르티 다음 단계 알려줘"]
RATES = [-2, 0, 2, 4]
SNRS = [None, 20, 10, 5]  # dB of speech over fan-like noise; None = clean

# The name as Whisper may spell it, first in the text, with an optional "헤이"/"야" around it.
WAKE = re.compile(r"^\W*(?:(?:헤이|hey|에이|야|저기)\W*)?(?:토르티|토르띠|또르티|또르띠|도르티|토르치|토르트)(?:야|아)?(?:\W|$)",
                  re.IGNORECASE)


def synthesize(out: Path) -> list[tuple[Path, str, int]]:
    """Heami saying each phrase at each rate, as 16 kHz mono WAVs."""
    import pythoncom
    import win32com.client

    from torti.tts import _ONECORE

    pythoncom.CoInitialize()
    voice = win32com.client.Dispatch("SAPI.SpVoice")
    tok = None
    try:
        cat = win32com.client.Dispatch("SAPI.SpObjectTokenCategory")
        cat.SetId(_ONECORE, False)
        tok = next((t for t in cat.EnumerateTokens() if "Heami" in t.GetDescription()), None)
    except Exception:  # noqa: BLE001 - OneCore voices are optional
        pass
    tok = tok or next((t for t in voice.GetVoices() if "Heami" in t.GetDescription()), None)
    if tok is None:
        sys.exit("Heami voice not found")
    voice.Voice = tok
    clips = []
    for i, text in enumerate(PHRASES):
        for rate in RATES:
            path = out / f"pos-{i}-r{rate:+d}.wav"
            stream = win32com.client.Dispatch("SAPI.SpFileStream")
            fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
            fmt.Type = 18  # SAFT16kHz16BitMono
            stream.Format = fmt
            stream.Open(str(path), 3)  # SSFMCreateForWrite
            voice.AudioOutputStream = stream
            voice.Rate = rate
            voice.Speak(text)
            stream.Close()
            clips.append((path, text, rate))
    return clips


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        data = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
        if w.getnchannels() > 1:
            data = data.reshape(-1, w.getnchannels()).mean(1)
        rate = w.getframerate()
    if rate != 16000:
        data = np.interp(np.arange(0, len(data), rate / 16000), np.arange(len(data)), data).astype(np.float32)
    return data


def trim_start(audio: np.ndarray) -> np.ndarray:
    """Drop leading silence (our VAD starts a segment at the speech, so the spike should too)."""
    frame = 480
    rms = np.sqrt(np.mean(audio[: len(audio) // frame * frame].reshape(-1, frame) ** 2, axis=1) + 1e-12)
    loud = np.nonzero(rms > max(rms.max() * 0.1, 0.005))[0]
    return audio[max(0, loud[0] * frame - 1600):] if len(loud) else audio


def fan_noise(n: int, rng: np.random.Generator) -> np.ndarray:
    """Broadband noise with a low-frequency tilt and a motor hum, roughly a fume extractor."""
    white = rng.standard_normal(n).astype(np.float32)
    brown = np.cumsum(white)
    brown -= np.convolve(brown, np.ones(801) / 801, mode="same")  # keep it from drifting
    t = np.arange(n) / 16000
    hum = 0.3 * np.sin(2 * np.pi * 120 * t) + 0.15 * np.sin(2 * np.pi * 240 * t)
    noise = brown / (np.abs(brown).max() + 1e-9) + 0.4 * white / 4 + hum
    return (noise / np.sqrt(np.mean(noise ** 2))).astype(np.float32)


def mix(speech: np.ndarray, snr: float | None, rng: np.random.Generator) -> np.ndarray:
    if snr is None:
        return speech
    level = np.sqrt(np.mean(speech[np.abs(speech) > 0.01] ** 2)) if np.any(np.abs(speech) > 0.01) else 0.05
    noise = fan_noise(len(speech) + 8000, rng)[: len(speech) + 8000] * level / (10 ** (snr / 20))
    out = noise.copy()
    out[4000:4000 + len(speech)] += speech  # noise before and after, like a real segment
    return np.clip(out, -1, 1).astype(np.float32)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=1.5, help="how much of each segment is transcribed")
    ap.add_argument("--history", default=os.path.join(os.environ.get("LOCALAPPDATA", ""), "Torti", "history"))
    ap.add_argument("--out", default=None, help="where synthesized clips go (default: a temp folder)")
    ap.add_argument("--cpu", action="store_true",
                    help="same model on the CPU (int8, 2 threads, low priority): leaves the GPU to a game")
    ap.add_argument("--quick", action="store_true", help="Torti's prompt only, clean and 10 dB (for slow runs)")
    args = ap.parse_args()
    snrs, prompts = ([None, 10], [DEFAULT_PROMPT]) if args.quick else (SNRS, [DEFAULT_PROMPT, None])
    out = Path(args.out or tempfile.mkdtemp(prefix="torti-wake-"))
    out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)

    positives = synthesize(out)
    negatives = sorted(Path(args.history).glob("*/turn-*.wav"))
    print(f"{len(positives)} synthesized clips in {out}, {len(negatives)} recorded questions")

    if args.cpu:  # WhisperStt would fall back to "small" on the CPU; the point is Torti's own model
        import ctypes

        from faster_whisper import WhisperModel

        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)  # below normal
        stt = WhisperStt.__new__(WhisperStt)
        stt.model_name, stt.device, stt.compute_type = "large-v3-turbo", "cpu", "int8"
        stt.beam_size, stt.initial_prompt = 1, DEFAULT_PROMPT
        stt._model = WhisperModel(stt.model_name, device="cpu", compute_type="int8", cpu_threads=2)
    else:
        stt = WhisperStt()
    print(f"STT {stt.model_name} {stt.device}/{stt.compute_type}, warmup {stt.warmup():.2f}s, first {args.seconds}s")
    n = int(args.seconds * 16000)
    for prompt in prompts:
        stt.initial_prompt = prompt
        print(f"\n=== prompt: {prompt!r}")
        times = []
        for snr in snrs:
            hit, misses = 0, []
            for path, text, rate in positives:
                audio = mix(trim_start(read_wav(path)), snr, rng)[: n + (4000 if snr else 0)]
                res = stt.transcribe(audio)
                times.append(res.seconds)
                if WAKE.search(res.text):
                    hit += 1
                else:
                    misses.append(f"{text!r}@{rate:+d} -> {res.text!r}")
            print(f"  positives {'clean' if snr is None else f'SNR {snr} dB'}: {hit}/{len(positives)} detected"
                  + (f"; missed e.g. {misses[:3]}" if misses else ""))
        false = []
        for path in negatives:
            res = stt.transcribe(trim_start(read_wav(path))[:n])
            times.append(res.seconds)
            if WAKE.search(res.text):
                false.append(f"{path.parent.name}/{path.name}: {res.text!r}")
        print(f"  negatives: {len(false)}/{len(negatives)} falsely addressed" + (f": {false[:5]}" if false else ""))
        print(f"  transcription of {args.seconds}s: median {np.median(times) * 1000:.0f} ms, "
              f"max {np.max(times) * 1000:.0f} ms")


if __name__ == "__main__":
    t0 = time.perf_counter()
    main()
    print(f"\ntotal {time.perf_counter() - t0:.0f}s")
