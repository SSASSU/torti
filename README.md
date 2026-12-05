# Torti

납땜·전자 조립 작업용 **음성 + 비전 AI 도우미** (Windows GUI).

페달을 밟고 질문 → 책상 위 캠(Elgato 등)으로 작업물 캡처 → AI가 보고 음성으로 답변.

- 요구사항: [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md)
- 메인 플로우: **음성 입력 → AI 보조 → 음성 출력** (GUI는 보조)
- 구성: **Windows 네이티브** (음성·STT·TTS 로컬) + **Claude CLI** 연동
- 작업 관리: 작업 1개 = GitHub 저장소 1개. 기록·메모를 저장소에 올려 이어서 작업
- 상태: **M1(MVP) 진행 중**: 음성 루프, GUI, 작업자 세션, 신경망 음성, 호출어(기본 꺼짐) 동작. 설치 파일은 아직

## 설치

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt

# 자연스러운 남성 목소리 (Chatterbox, GPU). 없으면 Windows 기본 음성으로 동작
py -3.12 -m venv .venv-tts
.venv-tts\Scripts\python -m pip install --no-deps -r requirements-tts.txt
```

라이브러리, 모델, 다운로드 캐시는 모두 프로젝트 폴더 안(`.venv*/`, `.cache/`)에 둡니다.
각 venv에 `pip.ini`(`cache-dir = <repo>\.cache\pip`)를 두면 pip 캐시도 프로젝트 안에 쌓입니다.

## GUI 실행

```powershell
.venv\Scripts\python -m torti --mic "Wave:3"          # 옵션은 %LOCALAPPDATA%\Torti\settings.json에 저장됨
```

- 말하기: F1(왼손)·페달·화면 버튼 (탭하면 자동 종료, 누른 채 말하면 뗄 때 종료). 말하기 어려우면 입력창에 입력
- 호출어: 화면 오른쪽 위 호출어 체크(또는 `--wake`)를 켜면 "토르티, 이 저항 몇 옴이야?"처럼 이름으로 시작하는 말을 페달 없이 받음. 이름만 부르면 삑 소리 뒤에 질문. 이름으로 시작하지 않는 말은 흘려듣고 저장·전송하지 않음. 소음 속에서는 "헤이 토르티"보다 "토르티"가 잘 됨. 기본 꺼짐
- 작업: 새 작업 / GitHub에서 이어서 / 기존 폴더 열기. 열면 저장소를 분석해 분야·진행 상황·말투를 맞춤
- 자료 띄우기: 회로도·도면 이미지를 띄우면 질문과 위치 표시가 그 자료 기준
- 위치 질문("D3 자리 어디야?")은 화면에 강조 표시
- 세션…: 작업 폴더에서 쓰던 Claude Code 세션을 불러와 이어서 대화
- 목소리: 기본 여성 (Windows Heami 음색을 Chatterbox가 따라 함). "남자 목소리로 바꿔" / "여자 목소리로 바꿔", 또는 `--tts-voice male`
- 카메라: 1080p 60fps 무압축으로 받아 프레임마다 보여 줌(받는 형식과 실측 fps는 로그 탭). 휠로 확대(최대 4배), 끌어서 이동, 두 번 클릭으로 전체. 사진은 질문에 필요할 때만 보냄(`--image auto`). Camera Hub처럼 카메라를 쥐는 앱이 켜져 있으면 화면에 안내가 뜨고, 닫으면 바로 연결
- 화면이 뒤집혀 보이면 ⟳ 버튼(90도씩)이나 "화면 뒤집어" (또는 `--camera-rotate 180`)
- 카메라가 창 전체를 채우고 대화·상태는 반투명 패널로 위에 뜸. 대화 패널은 "접기 ›" 버튼이나 "대화창 숨겨"로 접고, 오른쪽 "‹ 대화" 손잡이나 "대화창 보여줘"로 다시 폄(다음에 켤 때도 유지). F11·"패널 숨기기"는 위 막대까지 숨김
- 따라가기: "만능기판 따라가", "이 IC 추적해" → Claude가 찾아 이름을 붙이고 Torti가 화면에서 계속 따라감(초록 테두리). 확대 중이면 화면도 따라 움직임. 가려지거나 화면 밖에 나가면 테두리를 숨기고 GPU(OWLv2, `.venv-tts` 별도 프로세스, 약 0.9GB)와 처음 모습으로 다시 찾고, 못 찾으면 Claude가 다시 찾음(30초까지). "추적 꺼"로 끝. 추적 모델(0.7MB)은 처음 쓸 때 `.cache/trackers`에, GPU 모델은 `.cache/huggingface`에 받음. GPU 다시 찾기는 첫 추적 명령 때 켜져 약 10초 뒤 준비됨
- 카메라가 끊기거나 화면이 멈추면 스스로 다시 연결. 직접 하려면 "카메라 재연결"
- 작업자가 허용 목록 밖 명령을 만나면 "실행할까요?" → "응"/"실행해", "항상 허용", "하지 마". 지우기·강제 push 같은 명령은 작업 탭 버튼으로만

라이브러리와 모델은 모두 프로젝트 폴더 안(`.venv*/`, `.cache/`)에 둡니다.

## M0 콘솔 실행

준비물: Python 3.12, NVIDIA GPU(선택), [Claude CLI](https://code.claude.com) 구독 로그인.

```powershell
# 음성 루프: F1(또는 F1로 매핑한 페달)을 누르고 말하기
.venv\Scripts\python spike\m0_console.py --mic "Wave:3"

# 새 작업 시작 (미리 만든 빈 GitHub 저장소에 연결)
.venv\Scripts\python spike\m0_console.py --mic "Wave:3" --new "LED 큐브" --remote https://github.com/<user>/<repo>.git

# GitHub 저장소에서 이어서 하기 / 로컬 작업 이어서 하기
.venv\Scripts\python spike\m0_console.py --clone https://github.com/<user>/<repo>.git
.venv\Scripts\python spike\m0_console.py --project "LED-큐브"
```

음성 명령: "멈춰", "다시 말해줘", "새 대화", "취소", "천천히/빠르게", "기록해 둬, …", "깃허브에 올려줘".
작업 데이터와 기록은 `%LOCALAPPDATA%\Torti`에 저장됩니다.

점검용 스크립트: `spike/devices_check.py`(장치), `spike/bench_cli.py`(CLI 지연), `spike/e2e_selftest.py`(마이크 없이 전체 1회), `spike/camera_controls.py`(카메라 형식·조절 항목·화질 비교), `spike/thread_cpu.py`(실행 중 스레드별 CPU), `pytest tests`. 실시간 보기 초당 프레임과 비용: `TORTI_VIEW_FPS=1`로 실행.
