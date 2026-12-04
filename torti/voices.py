"""Voices for the neural TTS (Chatterbox). Its built-in voice is male; another voice needs a short
reference recording whose timbre it copies (voice prompt).

The female voice is made from Windows' own Korean voice "Microsoft Heami" (OneCore, installed with
Korean speech), so nothing is downloaded and no real person's voice is copied. Chatterbox keeps its
own natural delivery and takes the timbre. Kept to ~6 s: the vocoder works on prompt + sentence, so
a longer prompt makes every sentence slower (the built-in voice's prompt is ~6.3 s).
"""

from __future__ import annotations

import wave
from pathlib import Path

from .paths import data_dir

VOICES = {"male": "Chatterbox 기본 (남성)", "female": "Heami 음색 (여성)"}
_ONECORE = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices"
# Plain, warm, everyday sentences: the reference sets timbre and a little of the delivery.
REFERENCE_TEXT = "안녕하세요, 토르티예요. 인두는 삼백오십 도면 충분해요."  # ~6.3 s in Heami's voice


def reference_path(voice: str) -> Path | None:
    """The reference recording for ``voice`` (made on first use); None for the built-in voice."""
    if voice in (None, "", "male"):
        return None
    if voice == "female":
        path = data_dir() / "voices" / "female_heami.wav"
        if not path.exists():
            make_heami_reference(path)
        return path
    path = Path(voice)  # a wav file of a voice the user may use (their own, or one with consent)
    return path if path.exists() else None


def make_heami_reference(path: Path, text: str = REFERENCE_TEXT) -> Path:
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
    voice.AudioOutputStream = stream
    voice.Speak(text)
    stream.Close()
    with wave.open(str(path)) as w:  # sanity: something was written
        if w.getnframes() < w.getframerate():
            raise RuntimeError("Heami 참고 음성이 비어 있습니다")
    return path
