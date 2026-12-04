# Torti: Claude 작업 안내

손작업(납땜, 전자 조립 등)용 음성 + 비전 도우미. Windows 네이티브, PySide6.
사용법은 [README.md](README.md), 요구사항과 결정·실측 기록은 [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md).

## 작업 방식
- 브랜치 없이 `main`에 바로 커밋한다. 커밋과 push는 요청이 있을 때만. 커밋 전에 비밀값과 개인 경로가 없는지 확인한다.
- 커밋 메시지는 영어로, 기능 단위로 묶고 본문에 바뀐 점과 실측 수치를 적는다.
- 측정과 결정(채택·기각과 이유, 날짜)은 REQUIREMENTS.md 7.1 표에 남긴다. 할 일은 그 표의 "남은 것" 행, 진행 상태는 7장 마일스톤 표.
- 측정·실험 스크립트는 `spike/`, 단위 테스트는 `tests/` (`.venv\Scripts\python -m pytest tests`).
  장치 없이 GUI 확인: `spike/gui_design_preview.py`.

## 지켜야 할 것
- 유료 API 금지. AI는 Claude CLI 구독 로그인으로만 쓰고, CLI 실행 환경에서 `ANTHROPIC_API_KEY`를 뺀다 (NFR-04).
- 로컬 전용. 클라우드 서버, 도메인, 외부 인프라는 필요 없다.
- 라이브러리, 가상환경, 모델, 다운로드 캐시는 전부 프로젝트 폴더 안 (`.venv/`, `.venv-tts/`, `.cache/`). 사용자 프로필에 받지 않는다 (NFR-11).
  사용자 데이터는 `%LOCALAPPDATA%\Torti`, 실행 중 산출물은 `data/` (git 제외).
- 신경망 TTS는 `.venv-tts`의 별도 프로세스 (`requirements-tts.txt`를 `--no-deps`로 설치).

## 알아 둘 함정
- OpenCV DirectShow는 FOURCC를 크기보다 먼저 정하면 버린다. 크기를 정한 뒤 무압축 YUY2를 요청한다.
- Qt 미리보기는 Windows 배율(150% 등)에서 물리 픽셀 크기로 그리고 `setDevicePixelRatio`를 맞춘다. 아니면 Qt가 늘려 그려 흐려진다.
- 실시간 보기는 프레임마다(60fps) 도는 코드라 CPU 시간으로 잰다(벽시계 아님). OpenCV 스레드 풀은 호출 사이에 돌며 기다려 여러 코어를 쓴다: Torti는 `cv2.setNumThreads(1)`.
  `QLabel.setPixmap`은 부를 때마다 창 배치를 다시 하고 그림을 QIcon으로 바꿔 화면과 다른 배율을 잃는다: 보기(`ZoomView`)는 그림을 직접 그린다.
- `.venv\Scripts\python.exe`는 런처라 실제 Torti는 그 자식 프로세스다. 스레드별 CPU: `spike/thread_cpu.py`.
- `cv2.imread`는 한글 경로를 못 연다: `torti.camera.read_image`를 쓴다.
- 콘솔(cp949)에 장치 이름 등을 출력하면 인코딩 오류가 날 수 있다: `sys.stdout.reconfigure(encoding="utf-8")`.
