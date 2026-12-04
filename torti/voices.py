"""Voices for the neural TTS (Chatterbox). Its built-in voice is male; another voice needs a short
reference recording whose timbre it copies (voice prompt).

The female voice is made from Windows' own Korean voice "Microsoft Heami" (OneCore, installed with
Korean speech), so nothing is downloaded and no real person's voice is copied. Chatterbox takes the
timbre and also the pace: Heami at its normal rate made a slow, read-out voice (4.2-4.4 syllables/s
against 6.4-6.9 for the built-in voice, transcribed samples, spike/voice_sample_check.py), so the
reference is read 20% faster (5.8). Kept short: the vocoder works on prompt + sentence, so a longer
prompt makes every sentence slower (the built-in voice's prompt is ~6.3 s, this one 5.1 s).
"""

from __future__ import annotations

import wave
from pathlib import Path

from .paths import data_dir

VOICES = {"male": "Chatterbox 기본 (남성)", "female": "Heami 음색 (여성)"}
_ONECORE = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices"
# Plain, warm, everyday sentences: the reference sets timbre and a little of the delivery.
REFERENCE_TEXT = "안녕하세요, 토르티예요. 인두는 삼백오십 도면 충분해요."  # 5.1 s at rate 2 (6.3 s at 0)
REFERENCE_RATE = 2  # SAPI -10..10


def reference_path(voice: str) -> Path | None:
    """The reference recording for ``voice`` (made on first use); None for the built-in voice."""
    if voice in (None, "", "male"):
        return None
    if voice == "female":
        path = data_dir() / "voices" / f"female_heami_r{REFERENCE_RATE}.wav"  # a new rate makes a new file
        if not path.exists():
            make_heami_reference(path)
        return path
    path = Path(voice)  # a wav file of a voice the user may use (their own, or one with consent)
    return path if path.exists() else None


def make_heami_reference(path: Path, text: str = REFERENCE_TEXT, rate: int = REFERENCE_RATE) -> Path:
    import win32com.client

    path.parent.mkdir(parents=True, exist_ok=True)
    cat = win32com.client.Dispatch("SAPI.SpObjectTokenCategory")
    cat.SetId(_ONECORE, False)
    tokens = [t for t in cat.EnumerateTokens() if "Heami" in t.GetDescription()]
    if not tokens:
        raise LookupError("Windows 한국어 음성(Microsoft Heami)이 없습니다. 설정 > 시간 및 언어 > 음성에서 한국어를 추가하세요.")
    stream = win32com.client.Dispatch("SAPI.SpFileStream")
    fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
    fmt.Type = 26  # 24 kHz 16-bit mono, Chatterbox's vocoder rate
    stream.Format = fmt
    stream.Open(str(path), 3)
    voice = win32com.client.Dispatch("SAPI.SpVoice")
    voice.Voice = tokens[0]
    voice.Rate = rate
    voice.AudioOutputStream = stream
    voice.Speak(text)
    stream.Close()
    with wave.open(str(path)) as w:  # sanity: something was written
        if w.getnframes() < w.getframerate():
            raise RuntimeError("Heami 참고 음성이 비어 있습니다")
    return path
