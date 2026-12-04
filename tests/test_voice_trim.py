import numpy as np

from torti.voice_trim import expected_seconds, token_budget, trim

SR = 24000


def tone(seconds: float, amp: float = 0.2) -> np.ndarray:
    t = np.arange(int(SR * seconds)) / SR
    return (amp * np.sin(2 * np.pi * 180 * t)).astype(np.float32)


def quiet(seconds: float, amp: float = 0.0) -> np.ndarray:
    rng = np.random.default_rng(0)
    return (amp * rng.standard_normal(int(SR * seconds))).astype(np.float32)


TEXT = "먼저 전원 플러그가 뽑혀 있는지 확인해 주세요."  # 19 syllables, ~2.7 s


def test_expected_length_and_budget():
    assert abs(expected_seconds(TEXT) - 19 / 7) < 0.01
    assert token_budget(TEXT) == int(25 * (1.5 + 2 * 19 / 7))
    assert expected_seconds("...") == 0


def test_trailing_silence_is_shortened():
    audio = np.concatenate([tone(2.8), quiet(1.2)])
    out = trim(audio, SR, TEXT)
    assert abs(len(out) / SR - (2.8 + 0.15)) < 0.06


def test_runaway_after_the_sentence_is_cut():
    # sentence, a long pause, then murmur and the sentence again (what Chatterbox sometimes does)
    audio = np.concatenate([tone(2.6), quiet(1.0), quiet(4.0, 0.02), tone(2.5)])
    out = trim(audio, SR, TEXT)
    assert len(out) / SR < 2.9


def test_pause_inside_the_sentence_is_kept():
    # "좋아요," then a 0.6 s pause early in the sentence, then the rest
    audio = np.concatenate([tone(0.5), quiet(0.6), tone(2.2), quiet(0.3)])
    out = trim(audio, SR, TEXT)
    assert len(out) / SR > 3.3


def test_ending_is_faded_not_clipped():
    out = trim(np.concatenate([tone(2.8), quiet(1.0)]), SR, TEXT)
    assert abs(out[-1]) < 1e-3


def test_silence_or_tiny_input_left_alone():
    assert len(trim(quiet(1.0), SR, TEXT)) == SR
    tiny = tone(0.1)
    assert len(trim(tiny, SR, TEXT)) == len(tiny)


def test_voice_commands_and_builtin_voice():
    from torti.intent import match_command
    from torti.voices import reference_path

    assert match_command("여자 목소리로 바꿔줘") == "voice_female"
    assert match_command("남자 목소리로 바꿔") == "voice_male"
    assert reference_path("male") is None and reference_path("") is None
    assert reference_path("C:/nowhere/voice.wav") is None
