"""Wake word (FR-04): "토르티, …" asks without the pedal. The listener's rules run here on scripted
frames and transcripts; recall and false alarms on audio are measured in spike/wake_whisper.py."""

import queue
import threading
import time
import types

import numpy as np

import torti.engine as eng
from torti.audio import FRAME, Recorder, Utterance
from torti.config import Settings
from torti.sounds import Earcons
from torti.stt import DEFAULT_PROMPT, WhisperStt
from torti.wake import HEAD_S, WAKE_PROMPT, SpeechCutter, WakeListener, strip_wake


def test_strip_wake_finds_the_name_only_at_the_start():
    assert strip_wake("토르티, 이 저항 몇 옴이야?") == "이 저항 몇 옴이야?"
    assert strip_wake("헤이 토르티. 다음 단계 알려줘") == "다음 단계 알려줘"
    assert strip_wake("Hey 토르티, J2 어디야?") == "J2 어디야?"
    assert strip_wake("토르티야, 이거 봐") == "이거 봐"
    assert strip_wake("토르티") == "" and strip_wake("헤이 토르티.") == "" and strip_wake("토르티야!") == ""
    assert strip_wake("이거 토르티한테 물어볼까") is None  # a mention, not a call
    assert strip_wake("토르티나 좀 사 올까") is None
    assert strip_wake("") is None and strip_wake("저항 몇 옴이야?") is None


def _frame(voiced: bool) -> np.ndarray:
    return np.full(FRAME, 1000 if voiced else 0, np.int16)


def test_speech_cutter_keeps_the_lead_in_and_ends_after_the_silence():
    cut = SpeechCutter(end_silence_ms=700, min_speech_ms=250)
    pattern = [False] * 10 + [True] * 20 + [False] * 30
    ended_at = None
    for i, v in enumerate(pattern):
        if cut.feed(_frame(v), v, 0.1 if v else 0.0, float(i)):
            ended_at = i
            break
    assert ended_at == 10 + 20 + 23 - 1  # 23 silent frames = 0.69 s, the first count reaching 700 ms
    utt = cut.utterance(99.0)
    assert len(utt.audio) == (10 + 17 + 23) * FRAME  # 10 kept up to the start (300 ms), 17 voiced, 23 quiet
    assert utt.speech_start == 12.0 and utt.speech_end == 29.0 and utt.endpoint_at == 99.0
    assert not utt.manual_stop and utt.peak_rms == 0.1

    cut.reset()  # a click: speech starts, but too little of it is voice
    for i, v in enumerate([True] * 3 + [False] * 30):
        if cut.feed(_frame(v), v, 0.1, float(i)):
            break
    assert cut.utterance(0.0) is None

    cut = SpeechCutter(max_s=1.5)
    n = next(i for i in range(200) if cut.feed(_frame(True), True, 0.1, float(i)))
    assert len(cut.frames) == 50 and n == 49  # long talk is cut at max_s (started at frame 2 with 3)


class FakeRec:
    gate = 0.0

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self.untapped = False

    def tap(self) -> queue.Queue:
        return self.q

    def untap(self) -> None:
        self.untapped = True

    def speech_gate(self) -> float:
        return self.gate


def _listener(texts, paused=lambda: False):
    rec = FakeRec()
    got = {"wake": [], "call": 0, "drop": 0, "prompts": [], "logs": []}
    done = threading.Event()
    script = list(texts)

    def transcribe(audio, prompt):
        got["prompts"].append((len(audio), prompt))
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        text, logprob = item if isinstance(item, tuple) else (item, -0.1)
        return types.SimpleNamespace(text=text, logprob=logprob)

    def on_wake(utt, bare):
        got["wake"].append((utt, bare))
        done.set()

    def on_call():
        got["call"] += 1

    def on_drop():
        got["drop"] += 1
        done.set()

    w = WakeListener(rec, transcribe, on_wake, paused, on_call=on_call, on_drop=on_drop, log=got["logs"].append)
    w._voiced = lambda frame: (bool(frame[0]), 0.1 if frame[0] else 0.0)  # the VAD itself is webrtcvad's
    return w, rec, got, done


def _say(rec, voiced_frames, silent_after=30, silent_before=10):
    for v in [False] * silent_before + [True] * voiced_frames + [False] * silent_after:
        rec.q.put(_frame(v))


def _wait(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while not cond() and time.monotonic() < end:
        time.sleep(0.01)
    return cond()


def test_the_name_alone_wakes_torti_to_ask_for_the_question():
    w, rec, got, done = _listener(["토르티."])
    w.start()
    _say(rec, 18)  # 0.3 s kept + 0.54 s voice + 0.69 s quiet: shorter than the check, which sees it all
    assert done.wait(5)
    w.stop()
    (utt, bare), = got["wake"]
    assert bare and got["call"] == 0 and rec.untapped
    assert got["prompts"] == [(len(utt.audio), WAKE_PROMPT)] and "토르티" in WAKE_PROMPT  # the name, as measured
    assert w.heard == 1 and w.called == 1


def test_a_bare_name_whisper_is_unsure_of_is_ignored():
    # measured: noise came back as "토르티." at avg_logprob -0.49 .. -1.04, real calls at -0.01 .. -0.38
    w, rec, got, done = _listener([("토르티.", -0.69), ("토르티, 이거", -0.9), ("토르티.", -0.2)])
    w.start()
    _say(rec, 18)
    assert _wait(lambda: w.heard == 1)
    _say(rec, 18)  # unsure too, but words came after the name: never seen from noise
    assert done.wait(5)
    done.clear()
    _say(rec, 18)
    assert done.wait(5)
    w.stop()
    assert [bare for _, bare in got["wake"]] == [False, True] and w.called == 2
    assert any("무시" in t and "-0.69" in t for t in got["logs"])


def test_a_question_after_the_name_is_taken_whole():
    w, rec, got, done = _listener(["토르티, 이 저항 몇"])
    w.start()
    _say(rec, 90)  # 2.7 s of talk: the first 1.8 s is checked while it goes on
    assert done.wait(5)
    w.stop()
    (utt, bare), = got["wake"]
    assert not bare and got["call"] == 1  # "listening" shows as soon as the name is heard
    head = got["prompts"][0][0]
    assert head == round((0.3 + HEAD_S) / 0.03) * FRAME < len(utt.audio)


def test_talk_that_does_not_start_with_the_name_is_ignored():
    w, rec, got, done = _listener(["오늘 납땜 잘 되네", RuntimeError("cuda"), "토르티"])
    w.start()
    _say(rec, 90)
    _say(rec, 20)
    assert _wait(lambda: w.heard == 2)
    assert got["wake"] == [] and got["call"] == 0 and any("실패" in t for t in got["logs"])
    _say(rec, 20)  # still listening after a failed check
    assert done.wait(5)
    w.stop()
    assert len(got["wake"]) == 1


def test_a_call_cut_off_by_a_turn_or_torti_speaking_is_dropped():
    pause = threading.Event()
    w, rec, got, done = _listener(["토르티 이거"], paused=pause.is_set)
    w.start()
    _say(rec, 70, silent_after=0)
    assert _wait(lambda: got["call"] == 1)
    pause.set()  # e.g. the pedal went down
    rec.q.put(_frame(True))
    assert done.wait(5)
    pause.clear()
    _say(rec, 20)  # right after the pause ends: Torti's own echo, ignored
    time.sleep(0.2)
    w.stop()
    assert got["drop"] == 1 and got["wake"] == [] and w.heard == 1


def test_recorder_taps_idle_audio_only():
    rec = Recorder.__new__(Recorder)
    rec._listening = False
    rec._q = queue.Queue()
    rec._idle_rms = __import__("collections").deque(maxlen=10)
    rec._tap = None
    rec.level = 0.0
    block = np.full((FRAME, 1), 1000, np.int16)
    rec._callback(block, FRAME, None, None)  # no tap yet: nothing kept
    tap = rec.tap(max_s=0.06)  # room for two frames
    for _ in range(3):
        rec._callback(block, FRAME, None, None)  # the third is dropped, not an error
    assert tap.qsize() == 2 and rec._q.empty()
    rec._listening = True  # a question is being recorded: it goes there, not to the wake word
    rec._callback(block, FRAME, None, None)
    assert rec._q.qsize() == 1 and tap.qsize() == 2
    rec.untap()
    rec._listening = False
    rec._callback(block, FRAME, None, None)
    assert tap.qsize() == 2


def test_earcons_report_playing():
    e = Earcons.__new__(Earcons)
    e._lock = threading.Lock()
    e._buf = None
    assert not e.busy()
    e._buf = np.zeros(10, np.float32)
    assert e.busy()


def test_transcribe_takes_another_prompt_and_judges_echoes_by_it():
    seen = []

    class Model:
        def transcribe(self, audio, **kw):
            seen.append(kw["initial_prompt"])
            return [types.SimpleNamespace(text=" 토르티.")], types.SimpleNamespace(language_probability=0.9)

    stt = WhisperStt.__new__(WhisperStt)
    stt._model, stt.beam_size, stt.initial_prompt = Model(), 1, DEFAULT_PROMPT
    assert stt.transcribe(np.zeros(16000, np.float32)).text == ""  # its own prompt: the name alone is an echo
    assert stt.transcribe(np.zeros(16000, np.float32), prompt=None).text == "토르티."  # no hint, no echo
    assert seen == [DEFAULT_PROMPT, None]


# ------------------------------------------------------------------ engine
def _engine(texts, listened=None):
    events, said, played, listens, saved, raws = [], [], [], [], [], []
    e = eng.Engine(Settings(tts_engine="sapi"), lambda kind, data: events.append((kind, data)))
    script = list(texts)

    def transcribe(audio, prompt=None, raw=False):
        raws.append(raw)
        return types.SimpleNamespace(text=script.pop(0), seconds=0.1, language_probability=0.9)

    def listen(**kw):
        listens.append(kw)
        return listened

    e.stt = types.SimpleNamespace(transcribe=transcribe)
    e.rec = types.SimpleNamespace(listen=listen, noise_floor=0.0, gate=0.0, min_rms=0.003)
    e.earcons = types.SimpleNamespace(play=played.append, duration_ms=lambda name: 100, busy=lambda: False)
    e.history = types.SimpleNamespace(next_id=lambda: 1, save_wav=lambda i, a: saved.append(i) or "turn.wav")
    e.tts = types.SimpleNamespace(busy=lambda: False, say=said.append)
    e._respond = lambda text, shot, tm, turn_id, speak: said.append(("respond", text))
    return e, types.SimpleNamespace(events=events, said=said, played=played, listens=listens, saved=saved,
                                    raws=raws)


def _utt(seconds=2.0):
    return Utterance(np.zeros(int(seconds * 16000), np.float32), 1.0, 2.0, 2.5, 0.1, False)


def test_wake_turn_answers_the_question_that_came_with_the_name():
    e, t = _engine(["토르티, 이 저항 몇 옴이야?"])
    e.run_turn(1.0, _utt(), bare=False)
    assert t.said == [("respond", "이 저항 몇 옴이야?")]
    assert t.played == ["accept"] and t.listens == []  # no "speak now" beep: the question is already here
    assert ("heard", {"text": "이 저항 몇 옴이야?", "source": "voice", "stt_ms": 100}) in t.events
    assert t.raws == [True] and t.saved == [1]


def test_wake_turn_with_only_the_name_listens_for_the_question():
    e, t = _engine(["토르티.", "다음 단계 알려줘"], listened=_utt(1.5))
    e.run_turn(1.0, _utt(), bare=False)  # longer than the check: the whole of it was only the name
    assert t.played == ["listen", "accept"] and len(t.listens) == 1
    assert t.said == [("respond", "다음 단계 알려줘")]
    assert t.raws == [True, False]  # the question after the beep goes through the usual filters

    e, t = _engine(["J2 어디야?"], listened=_utt(1.5))
    e.run_turn(1.0, _utt(1.0), bare=True)  # the listener already knew: straight to the beep
    assert t.played == ["listen", "accept"] and t.said == [("respond", "J2 어디야?")]


def test_wake_turn_drops_speech_that_does_not_start_with_the_name():
    for heard in ("이거 토르티한테 물어볼까", "토르테, 이거 뭐야?", ""):
        e, t = _engine([heard])
        e.run_turn(1.0, _utt(), bare=False)
        assert t.said == [] and t.played == [] and t.saved == []  # nothing answered, beeped or kept
        assert not any(heard and heard in str(data) for _, data in t.events)  # not even in the log


def test_wake_is_paused_while_torti_is_busy_and_goes_through_the_trigger_queue():
    e, *_ = _engine([])
    assert not e._wake_paused()
    e.key_down = True
    assert e._wake_paused()
    e.key_down = False
    e.tts = types.SimpleNamespace(busy=lambda: True)
    assert e._wake_paused()
    e.tts = types.SimpleNamespace(busy=lambda: False)
    e.turn = threading.Thread(target=time.sleep, args=(0.3,))
    e.turn.start()
    assert e._wake_paused()
    e.turn.join()
    u = _utt()
    e._on_wake(u, True)
    assert e.triggers.get_nowait() == ("wake", (u, True))
    e.state = eng.IDLE
    e._on_call()
    assert e.state == eng.LISTENING
    e._on_call_dropped()
    assert e.state == eng.IDLE


def test_set_wake_before_start_only_remembers():
    e, t = _engine([])
    assert e.set_wake(True) is False and e.s.wake and e.wake is None
    assert t.events[-1] == ("wake", {"on": False})
