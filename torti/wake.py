"""Wake word (FR-04): "토르티, 이 저항 몇 옴이야?" asks without the pedal or F1.

No extra engine or model: while Torti is idle, each stretch of speech the microphone hears is cut out
with the same VAD gate as a question, and the speech model Torti already has loaded writes down its
first HEAD_S seconds. Speech that starts with the name is for Torti; anything else is dropped unheard
(nothing is saved, logged or sent). The question may follow the name in the same breath, or after a
pause: the name alone gets the usual "listening" beep. Off by default (settings ``wake``); measured
with spike/wake_whisper.py, decisions in REQUIREMENTS 7.1.
"""

from __future__ import annotations

import collections
import queue
import re
import threading
import time
from collections.abc import Callable

import numpy as np
import webrtcvad

from .audio import FRAME, FRAME_S, SAMPLE_RATE, Recorder, Utterance
from .stt import DEFAULT_PROMPT

# The name as Whisper writes it, first in the text, with an optional call before or after it
# ("헤이 토르티", "토르티야"). Later in a sentence ("이거 토르티한테 물어볼까") it is only a mention.
WAKE = re.compile(r"^\W*(?:(?:헤이|hey|에이|야|저기)\W*)?(?:토르티|토르띠|또르티|또르띠|도르티|토르치|토르트)"
                  r"(?:야|아)?(?:\W+|$)", re.IGNORECASE)
HEAD_S = 1.5  # how much of each stretch of speech (after the 0.3 s kept before it) is checked for the name
# Measured (spike/wake_whisper.py, Heami at 4 rates): with this hint, which ends in the name, Whisper
# finds it in 24/24 clean calls and 20/24 at 20 dB fan noise; without a hint only 15/24 and 10/24 (it
# writes "토 루티", "TORTI", "토르기"). The price: for noise and some real questions it writes the
# name alone ("토르티.", 7 of 101 stretches of recorded questions), but unsure of it: avg_logprob
# -0.49 .. -1.04, while real calls of the name alone were -0.01 .. -0.38. So a bare name must be sure.
WAKE_PROMPT: str | None = DEFAULT_PROMPT
BARE_MIN_LOGPROB = -0.4
HOLDOFF_S = 0.6  # after Torti's own voice or beeps stop: their echo must not count as speech
GATE_EVERY_S = 1.0  # how often the speech gate follows the room's noise level


def strip_wake(text: str) -> str | None:
    """The words after the wake phrase ("" for the name alone), or None if the text is not for Torti."""
    m = WAKE.match(text)
    return None if m is None else text[m.end():].strip()


class SpeechCutter:
    """Cuts speech out of a stream of 30 ms frames with the rules of ``Recorder.listen`` (tap mode):
    speech starts when 3 of 5 frames are voiced (keeping 300 ms before it) and ends after
    ``end_silence_ms`` without a voiced frame; shorter than ``min_speech_ms`` of voice is not speech."""

    def __init__(self, end_silence_ms: int = 700, max_s: float = 15.0, preroll_ms: int = 300,
                 min_speech_ms: int = 250) -> None:
        self.silence_needed = max(1, int(end_silence_ms / 1000 / FRAME_S))
        self.max_frames = int(max_s / FRAME_S)
        self.min_voiced = int(min_speech_ms / 1000 / FRAME_S)
        self._preroll: collections.deque[np.ndarray] = collections.deque(maxlen=max(1, int(preroll_ms / 1000 / FRAME_S)))
        self.preroll_s = self._preroll.maxlen * FRAME_S
        self.reset()

    def reset(self) -> None:
        self._preroll.clear()
        self._recent: collections.deque[bool] = collections.deque(maxlen=5)
        self.frames: list[np.ndarray] | None = None  # a list while inside speech
        self.voiced = self.silent_run = 0
        self.start = self.last_voiced = 0.0
        self.peak = 0.0

    @property
    def active(self) -> bool:
        return self.frames is not None

    def seconds(self) -> float:
        return len(self.frames) * FRAME_S if self.frames else 0.0

    def audio(self, seconds: float | None = None) -> np.ndarray:
        frames = self.frames or []
        if seconds is not None:
            frames = frames[: int(round(seconds / FRAME_S))]
        return np.concatenate(frames).astype(np.float32) / 32768 if frames else np.zeros(0, np.float32)

    def feed(self, frame: np.ndarray, voiced: bool, rms: float, now: float) -> bool:
        """Add one frame. True when a stretch of speech just ended: take it with ``utterance()``."""
        if self.frames is None:
            self._preroll.append(frame)
            self._recent.append(voiced)
            if sum(self._recent) >= 3:
                self.frames = list(self._preroll)
                self.voiced = sum(self._recent)
                self.start = self.last_voiced = now
                self.peak = rms
            return False
        self.frames.append(frame)
        self.peak = max(self.peak, rms)
        if voiced:
            self.voiced += 1
            self.silent_run = 0
            self.last_voiced = now
        else:
            self.silent_run += 1
        return self.silent_run >= self.silence_needed or len(self.frames) >= self.max_frames

    def utterance(self, now: float) -> Utterance | None:
        """The speech just ended, or None if too little of it was voice (a click, a cough)."""
        if not self.frames or self.voiced < self.min_voiced:
            return None
        return Utterance(self.audio(), self.start, self.last_voiced, now, self.peak, False)


class WakeListener:
    """Listens for the name while Torti is idle; runs on its own thread.

    ``transcribe(audio, prompt)`` returns an STT result, unfiltered (``.text``, ``.logprob``).
    ``paused()`` is True while a turn runs or Torti makes
    a sound. ``on_call()`` fires as soon as the name is heard (the question may still be going on),
    ``on_drop()`` if that speech is then lost, and ``on_wake(utterance, bare)`` when it ends;
    ``bare`` means it was the name alone, so Torti should ask for the question.
    """

    def __init__(self, rec: Recorder, transcribe: Callable[[np.ndarray, str | None], object],
                 on_wake: Callable[[Utterance, bool], None], paused: Callable[[], bool],
                 on_call: Callable[[], None] | None = None, on_drop: Callable[[], None] | None = None,
                 log: Callable[[str], None] | None = None, prompt: str | None = WAKE_PROMPT,
                 vad_level: int = 2, end_silence_ms: int = 700) -> None:
        self.rec, self.transcribe, self.on_wake, self.paused = rec, transcribe, on_wake, paused
        self.on_call = on_call or (lambda: None)
        self.on_drop = on_drop or (lambda: None)
        self.log = log or (lambda _t: None)
        self.prompt = prompt
        self._vad = webrtcvad.Vad(vad_level)  # its own: the turn thread's listen() uses the Recorder's
        self.cutter = SpeechCutter(end_silence_ms=end_silence_ms)
        self.heard = self.called = 0  # stretches of speech checked, and how many were for Torti
        self._q: queue.Queue[np.ndarray] | None = None
        self._thread: threading.Thread | None = None
        self._running = False

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._q = self.rec.tap()
        self._thread = threading.Thread(target=self._run, daemon=True, name="torti-wake")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self.rec.untap()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)
        self._thread = None

    @property
    def running(self) -> bool:
        return self._running

    def _voiced(self, frame: np.ndarray) -> tuple[bool, float]:
        rms = float(np.sqrt(np.mean((frame.astype(np.float32) / 32768) ** 2)))
        if len(frame) != FRAME or rms < self.rec.gate:
            return False, rms
        return self._vad.is_speech(frame.tobytes(), SAMPLE_RATE), rms

    def check(self, audio: np.ndarray) -> str | None:
        """Text after the name if ``audio`` starts with it, else None."""
        self.heard += 1
        try:
            res = self.transcribe(audio, self.prompt)
        except Exception as e:  # noqa: BLE001 - a failed check must not stop listening
            self.log(f"호출어 확인 실패: {e}")
            return None
        rest = strip_wake(res.text)
        if rest == "" and res.logprob < BARE_MIN_LOGPROB:
            self.log(f"호출어 무시: {res.text!r} (확신 {res.logprob:.2f}, 소음을 이름으로 적은 듯)")
            return None
        if rest is not None:
            self.called += 1
            self.log(f"호출어: {res.text!r} (확신 {res.logprob:.2f})")
        return rest

    def _run(self) -> None:
        cutter = self.cutter
        verdict: str | None | bool = False  # False: not checked yet; None: not for Torti; str: for Torti
        holdoff = next_gate = 0.0
        head_s = cutter.preroll_s + HEAD_S
        checked = 0  # samples the check saw
        while self._running:
            try:
                frame = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            now = time.perf_counter()
            if self.paused():
                if cutter.active and isinstance(verdict, str):
                    self.on_drop()
                cutter.reset()
                verdict = False
                holdoff = now + HOLDOFF_S
                continue
            if now < holdoff:
                continue
            if now >= next_gate:
                self.rec.speech_gate()  # follows the room's level, as listen() does before a question
                next_gate = now + GATE_EVERY_S
            voiced, rms = self._voiced(frame)
            ended = cutter.feed(frame, voiced, rms, now)
            if not cutter.active:
                continue
            if verdict is False and (ended or cutter.seconds() >= head_s):
                head = cutter.audio(head_s)
                checked = len(head)
                verdict = self.check(head)
                if isinstance(verdict, str) and not ended:
                    self.on_call()
            if ended:
                utt = cutter.utterance(now)
                if isinstance(verdict, str):
                    if utt is None:
                        self.on_drop()
                    else:
                        # the check saw all of it and found only the name: "토르티" ... (waits for the beep)
                        self.on_wake(utt, verdict == "" and len(utt.audio) <= checked)
                cutter.reset()
                verdict = False
