import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from torti.intent import match_command, match_note, needs_image  # noqa: E402
from torti.speech_text import (  # noqa: E402
    SentenceSplitter, first_chunk, sino, speakable, spell_letters, spell_numbers)


def test_korean_number_reading():
    assert sino(128) == "백이십팔" and sino(350) == "삼백오십" and sino(10000) == "만" and sino(1100) == "천백"
    assert spell_numbers("LED 16개, 3번 핀") == "LED 열여섯 개, 삼번 핀"
    assert spell_numbers("4.7 킬로옴, 350도") == "사 점 칠 킬로옴, 삼백오십도"
    assert spell_numbers("LM317과 1N5408") == "LM삼일칠과 일N오사공팔"
    assert spell_numbers("세 번째 말고 2번째, 20개") == "세 번째 말고 두 번째, 스무 개"
    assert spell_numbers("1,000 옴") == "천 옴"


def test_first_chunk_splits_long_opening_at_comma():
    # a short call stays with its sentence: alone it ended like a full stop and sounded robotic
    assert first_chunk("좋아요! 이제 LED 열여섯 개를 달 차례예요.") == ("좋아요! 이제 LED 열여섯 개를 달 차례예요.", "")
    assert first_chunk("오케이, 오늘 납땜 연습 잘했어.") == ("오케이, 오늘 납땜 연습 잘했어.", "")
    assert first_chunk("네, 우퍼 구멍부터 뚫어요.") == ("네, 우퍼 구멍부터 뚫어요.", "")
    head, rest = first_chunk("우퍼 구멍 지름은 백이십팔 밀리미터이고, 트위터 쪽은 기록이 없어요.")
    assert head == "우퍼 구멍 지름은 백이십팔 밀리미터이고," and rest == "트위터 쪽은 기록이 없어요."
    assert first_chunk("짧은 문장.") == ("짧은 문장.", "")


def test_splitter_streams_sentences_and_keeps_decimals():
    s = SentenceSplitter()
    out = []
    for chunk in ["4.", "7킬로옴으로 보여요", ". 멀티미터로", " 확인하세요.", " 끝"]:
        out += s.feed(chunk)
    assert out == ["4.7킬로옴으로 보여요.", "멀티미터로 확인하세요."]
    assert s.flush() == ["끝"]


def test_splitter_joins_tiny_fragments():
    s = SentenceSplitter(min_chars=6)
    assert s.feed("네. 괜찮아 보여요. ") == ["네. 괜찮아 보여요."]


def test_speakable_units_and_markdown():
    assert speakable("**4.7kΩ** 저항") == "4.7 킬로옴 저항"
    assert speakable("10µF, 350°C, 5V, 20mA") == "10 마이크로패럿, 350 도, 5 볼트, 20 밀리암페어"
    assert speakable("- VCC는 8번 핀") == "VCC는 8번 핀"
    assert speakable("1kΩ×100") == "1 킬로옴 곱하기 100"


def test_commands():
    assert match_command("멈춰") == "stop"
    assert match_command("대화창 숨겨") == "hide_chat"
    assert match_command("채팅 꺼줘.") == "hide_chat"
    assert match_command("대화창 보여줘") == "show_chat"
    assert match_command("채팅창 열어 줘") == "show_chat"
    assert match_command("그만해.") == "stop"
    assert match_command("다시 말해줘") == "repeat"
    assert match_command("새 대화") == "new"
    assert match_command("취소") == "cancel"
    assert match_command("천천히 말해줘") == "slower"


def test_questions_are_not_commands():
    assert match_command("그만큼 넣어야 돼?") is None
    assert match_command("이거 잘 됐어?") is None
    assert match_command("인두 온도 몇 도로 해야 돼") is None


def test_sync_and_note():
    assert match_command("깃허브에 올려줘") == "sync"
    assert match_command("저장해") == "sync"
    assert match_note("기록해 둬, R3는 4.7킬로옴으로 바꿨어.") == "R3는 4.7킬로옴으로 바꿨어."
    assert match_note("메모: 플럭스 다 씀") == "플럭스 다 씀"
    assert match_note("이 저항 기록해 둬도 돼?") is None


def test_needs_image():
    assert needs_image("이 저항 몇 옴이야?")
    assert needs_image("방금 납땜한 거 괜찮아?")
    assert not needs_image("인두 온도 몇 도로 해야 돼?")
    assert not needs_image("플럭스는 왜 써?")
    assert needs_image("플럭스는 왜 써?", "always")


def test_speakable_drops_links_and_sources():
    from torti.speech_text import speakable

    assert speakable("Gen-5X는 격투 게임용 보드예요. 출처: [Brook](https://brook.com/x), [PDF](https://a.b/c.pdf)") == \
        "Gen-5X는 격투 게임용 보드예요."
    assert speakable("자세한 건 https://example.com/page 에 있어요") == "자세한 건 에 있어요"


def test_prompt_echo_is_not_speech():
    from torti.stt import DEFAULT_PROMPT, echoes_prompt

    project = "전자 · 아케이드 컨트롤러 작업 중 질문. 토르티, Brook, J2, GND."
    assert echoes_prompt("토르티.", DEFAULT_PROMPT)  # measured: a faint 0.57 s noise came back as this
    assert echoes_prompt(" 작업 중 질문. ", DEFAULT_PROMPT)
    assert echoes_prompt("토르티, Brook, J2, GND.", project)
    assert echoes_prompt("토르티", project)
    assert not echoes_prompt("토르티 이거 뭐야?", DEFAULT_PROMPT)  # a real question with the name
    assert not echoes_prompt("J2가 어디야?", project)
    assert not echoes_prompt("GND", project)  # one vocabulary word may be a short question: kept
    assert not echoes_prompt("", DEFAULT_PROMPT) and not echoes_prompt("토르티.", None)  # no prompt, no echo


def test_capital_letters_are_said_as_letter_names():
    assert spell_letters("USB랑 인두 전원만 끄고 쉬어.") == "유에스비랑 인두 전원만 끄고 쉬어."
    assert spell_letters("선 떨어진 OLED 케이블") == "선 떨어진 올레드 케이블"
    assert spell_letters(spell_numbers("LM317과 1N5408, J2")) == "엘엠삼일칠과 일엔오사공팔, 제이이"
    assert spell_letters("A 버튼은 GND로") == "에이 버튼은 지엔디로"
    assert spell_letters("Brook 보드, Arduino, LEDs") == "Brook 보드, Arduino, LEDs"  # words with small letters stay
    assert spell_letters("USB-C 단자") == "유에스비-씨 단자"
