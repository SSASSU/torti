r"""Wake word for the M0 comparison (FR-04): no extra engine, the STT model Torti already loads
writes down the start of each stretch of speech, and speech that begins with the name is for Torti.

The audio goes through the same path as in the app (torti/wake.py): webrtcvad behind the room-level
gate cuts it into stretches of speech, and the first HEAD_S seconds of each are checked.
Positives: Windows SAPI (Heami) says the wake word alone and before a question, at several speaking
rates, clean and over fan-like noise. Negatives: the recorded questions in the history folder (none
was said with the wake word). Prompts compared: none, and Torti's own (which contains the name).
Then the app's rule (torti/wake.py): the name alone must be sure (BARE_MIN_LOGPROB), and the whole
stretch, written down again, must still start with the name. Every check goes to --dump as JSON.

    .venv\Scripts\python spike\wake_whisper.py [--history DIR] [--out DIR] [--dump FILE] [--cpu] [--quick]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np
import webrtcvad

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from torti.audio import FRAME, NOISE_GATE_MAX, NOISE_PERCENTILE, NOISE_SNR, SAMPLE_RATE  # noqa: E402
from torti.stt import DEFAULT_PROMPT, WhisperStt  # noqa: E402
from torti.wake import BARE_MIN_LOGPROB, HEAD_S, SpeechCutter, strip_wake  # noqa: E402

PHRASES = ["토르티", "헤이 토르티", "토르티야", "토르티, 이거 뭐야?", "헤이 토르티, 이 저항 몇 옴이야?",
           "토르티 다음 단계 알려줘"]
BARE = {"토르티", "헤이 토르티", "토르티야"}
RATES = [-2, 0, 2, 4]
SNRS = [None, 20, 10, 5]  # dB of speech over fan-like noise; None = clean
MIN_RMS = 0.003  # settings.min_rms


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


def fan_noise(n: int, rng: np.random.Generator) -> np.ndarray:
    """Broadband noise with a low-frequency tilt and a motor hum, roughly a fume extractor."""
    white = rng.standard_normal(n).astype(np.float32)
    brown = np.cumsum(white)
    brown -= np.convolve(brown, np.ones(801) / 801, mode="same")  # keep it from drifting
    t = np.arange(n) / 16000
    hum = 0.3 * np.sin(2 * np.pi * 120 * t) + 0.15 * np.sin(2 * np.pi * 240 * t)
    noise = brown / (np.abs(brown).max() + 1e-9) + 0.4 * white / 4 + hum
    return (noise / np.sqrt(np.mean(noise ** 2))).astype(np.float32)


def place(speech: np.ndarray, snr: float | None, rng: np.random.Generator) -> np.ndarray:
    """Speech with 3 s of room before it (the gate learns the room) and 1.5 s after (the end is found)."""
    lead, tail = 3 * SAMPLE_RATE, int(1.5 * SAMPLE_RATE)
    loud = np.abs(speech) > 0.01
    level = np.sqrt(np.mean(speech[loud] ** 2)) if loud.any() else 0.05
    room = (fan_noise(lead + len(speech) + tail, rng) * level / (10 ** (snr / 20)) if snr is not None
            else np.zeros(lead + len(speech) + tail, np.float32))
    room[lead:lead + len(speech)] += speech
    return np.clip(room, -1, 1).astype(np.float32)


def heads(audio: np.ndarray, vad: webrtcvad.Vad) -> list[tuple[np.ndarray, np.ndarray]]:
    """What the app would check: (head audio, whole stretch) for each stretch of speech."""
    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
    frames = [pcm[i:i + FRAME] for i in range(0, len(pcm) - FRAME + 1, FRAME)]
    rms = np.array([np.sqrt(np.mean((f.astype(np.float32) / 32768) ** 2)) for f in frames])
    floor = float(np.percentile(rms, NOISE_PERCENTILE))
    gate = max(MIN_RMS, min(floor * NOISE_SNR, NOISE_GATE_MAX))
    cutter = SpeechCutter()
    head_s = cutter.preroll_s + HEAD_S
    out, head = [], None
    for f, r in zip(frames + [np.zeros(FRAME, np.int16)] * 40, list(rms) + [0.0] * 40):
        voiced = r >= gate and vad.is_speech(f.tobytes(), SAMPLE_RATE)
        ended = cutter.feed(f, voiced, float(r), 0.0)
        if cutter.active and head is None and (ended or cutter.seconds() >= head_s):
            head = cutter.audio(head_s)
        if ended:
            if cutter.utterance(0.0) is not None:
                out.append((head, cutter.audio()))
            cutter.reset()
            head = None
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", default=os.path.join(os.environ.get("LOCALAPPDATA", ""), "Torti", "history"))
    ap.add_argument("--out", default=None, help="where synthesized clips go (default: a temp folder)")
    ap.add_argument("--dump", default=None, help="write every check as JSON here")
    ap.add_argument("--cpu", action="store_true",
                    help="same model on the CPU (int8, 2 threads, low priority): leaves the GPU to a game")
    ap.add_argument("--quick", action="store_true", help="Torti's prompt only, clean and 10 dB (for slow runs)")
    args = ap.parse_args()
    snrs, prompts = ([None, 10], [DEFAULT_PROMPT]) if args.quick else (SNRS, [None, DEFAULT_PROMPT])
    out = Path(args.out or tempfile.mkdtemp(prefix="torti-wake-"))
    out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)
    vad = webrtcvad.Vad(2)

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
    print(f"STT {stt.model_name} {stt.device}/{stt.compute_type}, warmup {stt.warmup():.2f}s, "
          f"head {HEAD_S}s after the 0.3 s lead-in")
    dump = []

    def check(audio, full, prompt, **info):
        res = stt.transcribe(audio, prompt=prompt, raw=True)
        rest = strip_wake(res.text)
        bare = rest == "" and len(full) <= len(audio)
        named = rest is not None  # the name first, before the rule
        called = named and (rest != "" or res.logprob >= BARE_MIN_LOGPROB)
        final, whole = None, None
        if called:  # what the engine then does with it
            if bare:
                final = "bare"
            else:
                whole = stt.transcribe(full, prompt=DEFAULT_PROMPT, raw=True).text
                rest2 = strip_wake(whole)
                final = "drop" if rest2 is None else "bare" if rest2 == "" else "question"
        row = dict(info, prompt=prompt, text=res.text, no_speech=round(res.no_speech, 3),
                   logprob=round(res.logprob, 3), ms=round(res.seconds * 1000), woke=named, called=called,
                   bare=bare, final=final, whole=whole, seconds=round(len(full) / SAMPLE_RATE, 2))
        dump.append(row)
        return row

    for prompt in prompts:
        print(f"\n=== prompt: {prompt!r}")
        times = []
        for snr in snrs:
            named = called = asked = 0
            misses, stretches = [], 0
            for path, text, rate in positives:
                rows = [check(h, f, prompt, kind="pos", phrase=text, rate=rate, snr=snr)
                        for h, f in heads(place(read_wav(path), snr, rng), vad)]
                stretches += len(rows)
                times += [r["ms"] for r in rows]
                named += any(r["woke"] for r in rows)
                ok = [r["final"] for r in rows if r["final"] in ("bare", "question")]
                called += bool(ok)
                asked += text in BARE or "question" in ok  # a question said with the name came with it
                if not ok:
                    misses.append(f"{text!r}@{rate:+d} -> {[(r['text'], r['logprob'], r['final']) for r in rows]}")
            print(f"  positives {'clean' if snr is None else f'SNR {snr} dB'}: name first {named}, "
                  f"called {called}/{len(positives)}, question kept {asked} ({stretches} stretches)"
                  + (f"; missed {misses}" if misses else ""))
        false, rejected, stretches = [], 0, 0
        for path in negatives:
            rows = [check(h, f, prompt, kind="neg", file=f"{path.parent.name}/{path.name}")
                    for h, f in heads(read_wav(path), vad)]
            stretches += len(rows)
            times += [r["ms"] for r in rows]
            rejected += sum(r["woke"] and not r["called"] for r in rows)
            false += [f"{r['file']}: {r['text']!r} -> {r['final']} ({r['whole']!r}, logprob {r['logprob']})"
                      for r in rows if r["final"] in ("bare", "question")]
        print(f"  negatives: {len(false)} false wakes in {stretches} stretches of {len(negatives)} recordings, "
              f"{rejected} bare names rejected as unsure" + (f": {false}" if false else ""))
        print(f"  check time: median {np.median(times):.0f} ms, max {np.max(times):.0f} ms")
    if args.dump:
        Path(args.dump).write_text(json.dumps(dump, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n{len(dump)} checks written to {args.dump}")


if __name__ == "__main__":
    t0 = time.perf_counter()
    main()
    print(f"\ntotal {time.perf_counter() - t0:.0f}s")
