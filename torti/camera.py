"""Webcam capture: a background thread keeps the latest frame so a snapshot is instant (FR-12)."""

from __future__ import annotations

import collections
import threading
import time

import cv2
import numpy as np

_BACKENDS = {"dshow": cv2.CAP_DSHOW, "msmf": cv2.CAP_MSMF, "any": cv2.CAP_ANY}
ROTATIONS = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}
UNCOMPRESSED = {"YUY2", "NV12"}
CAMERA_BUSY = "다른 앱이 카메라를 쓰는 중 · Camera Hub 등을 닫아 주세요"


def fourcc_text(code: float) -> str:
    """CAP_PROP_FOURCC value as text, e.g. 'YUY2'."""
    c = int(code)
    return "".join(chr((c >> 8 * i) & 0xFF) for i in range(4)).strip("\0 ")


def format_text(fourcc: str, width: int, height: int, fps: float) -> str:
    """What the camera actually delivers, for the log; compressed video is called out because it
    costs fine detail (MJPG: about 25% less, with 8x8 blocks, on the Facecam MK.2)."""
    kind = "무압축" if fourcc in UNCOMPRESSED else "압축 영상 - 화질 손실, USB 3 포트인지 확인"
    rate = f" {fps:.0f}fps" if fps > 0 else ""  # DirectShow reports -1 until frames flow
    return f"{fourcc or '?'} {width}x{height}{rate} {kind}"


def _com_init() -> None:
    """DirectShow enumeration is COM, which must be initialized on every thread that uses it
    (comtypes only does it for the thread that first imports it)."""
    try:
        import comtypes

        comtypes.CoInitialize()  # S_FALSE when already done on this thread: fine
    except Exception:  # noqa: BLE001 - e.g. thread already in another COM mode; enumeration may still work
        pass


def list_cameras() -> list[str] | None:
    """DirectShow video input names (list position == OpenCV CAP_DSHOW index); None if enumeration failed."""
    _com_init()
    try:
        from pygrabber.dshow_graph import FilterGraph

        return FilterGraph().get_input_devices()
    except Exception:  # noqa: BLE001 - enumeration is best effort
        return None


def resolve_camera(name: str | None = None) -> tuple[int, str | None]:
    """Pick a camera by name substring, else the first non-virtual device (FR-10)."""
    names = list_cameras() or []
    if name:
        for i, n in enumerate(names):
            if name.lower() in n.lower():
                return i, n
        raise LookupError(f"카메라를 찾을 수 없습니다: {name!r} (목록: {names})")
    for i, n in enumerate(names):
        if "virtual" not in n.lower():
            return i, n
    return 0, names[0] if names else None


class Camera:
    """Keeps the latest frame. If the camera is unplugged or moved to another port it reconnects by
    itself (by device name, since the index can change), and an old frame is never handed out."""

    STALE_S = 2.0  # a frame older than this is not the desk any more
    GIVE_UP_S = 1.5  # this long without frames: close and reconnect
    RATE_SKIP, RATE_S = 10, 2.0  # after a connect: frames to skip, then seconds to count for the measured rate
    FROZEN_S = 3.0  # frames still coming but all the same this long: the driver is stuck, reconnect
    FROZEN_EVERY = 15  # compare a few pixels every this many frames (a live sensor always has noise)

    def __init__(self, want: str | None = None, width: int = 1920, height: int = 1080,
                 backend: str = "dshow", index: int | None = None, on_change=None) -> None:
        """``want``: name substring from settings; None picks the first real (non-virtual) camera.
        ``index`` forces a DirectShow index (spikes). ``on_change(text)`` reports connect/disconnect."""
        self.want, self.index, self.width, self.height, self.backend = want, index, width, height, backend
        self.name: str | None = None  # device actually in use
        self.format = ""  # what the driver delivers, e.g. "YUY2 1920x1080 60fps 무압축"
        self.problem: str | None = None  # why there are no frames, for the view; None when not known
        self._fmt: tuple[str, int, int] = ("", 0, 0)  # fourcc, width, height of the open mode
        self._forced = index is not None
        self._on_change = on_change
        self.reconnects = 0
        self.rotate = 0  # degrees clockwise (0/90/180/270): the camera may look at the desk from the far side
        self._cap: cv2.VideoCapture | None = None
        self._frame: np.ndarray | None = None
        self._frame_time = 0.0
        self.frame_id = 0  # counts frames, so a viewer can tell a new frame from one it already drew
        self._lock = threading.Lock()
        self._fresh = threading.Condition(self._lock)  # notified on every new frame (wait_frame)
        self._running = False
        self._thread: threading.Thread | None = None
        self._recent: collections.deque[np.ndarray] = collections.deque(maxlen=8)  # for snapshot_still
        self._reset = threading.Event()  # reconnect() asks the capture thread to start over

    def _pick(self) -> bool:
        """Find the device again; a replugged camera can come back under another index."""
        if self._forced:
            return True
        names = list_cameras()
        if names is None:  # enumeration itself failed: only a device we already know is safe to reopen
            return self.index is not None and self.name is not None
        if self.name in names:
            self.index = names.index(self.name)
            return True
        for i, n in enumerate(names):
            if (self.want.lower() in n.lower()) if self.want else ("virtual" not in n.lower()):
                self.index, self.name = i, n
                return True
        return False  # only virtual cameras (or not the wanted one): wait instead of showing a placeholder

    def _connect(self) -> bool:
        if not self._pick():
            self.problem = None  # not plugged in (yet): waiting is all there is to say
            return False
        cap = cv2.VideoCapture(self.index, _BACKENDS[self.backend])
        if not cap.isOpened():
            cap.release()
            # Listed but refusing to open: another program has it. The camera's own app (Camera Hub)
            # holds it exclusively, and Torti would otherwise just say "reconnecting" forever.
            if self.problem is None:
                self._report(f"카메라를 열 수 없음: {self.name or self.index} - 다른 프로그램(Camera Hub 등)이 "
                             f"쓰고 있으면 닫아 주세요. 닫으면 바로 연결합니다")
            self.problem = CAMERA_BUSY
            return False
        self.problem = None
        # Size first, then the pixel format: OpenCV's DirectShow backend applies a FOURCC to the size
        # already set, and one set before the size is dropped (the old MJPG request never took effect).
        # Uncompressed YUY2 1080p60 is what the Facecam MK.2 gives over USB 3; real MJPG measured
        # about 25% less fine detail with visible 8x8 blocks (spike/camera_controls.py --stream).
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        if self.backend == "dshow":
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"YUY2"))  # falls back by itself if absent
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self._fmt = (fourcc_text(cap.get(cv2.CAP_PROP_FOURCC)), int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                     int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        self.format = format_text(*self._fmt, cap.get(cv2.CAP_PROP_FPS))
        self._cap = cap
        return True

    def _rate_text(self, fps: float, nominal: float) -> str:
        """The measured frame rate for the log, with a hint when it falls short of the camera mode."""
        self.format = format_text(*self._fmt, fps)
        text = f"카메라 실측: {self.format}"
        if nominal > 0 and fps < nominal * 0.8:
            text += (f" - 카메라 설정은 {nominal:.0f}fps. 조명이 어두우면 카메라가 노출 시간을 늘리느라 "
                     f"초당 프레임을 줄일 수 있습니다")
        return text

    def open(self, timeout: float = 5.0) -> bool:
        """Start capturing. True if a frame came within ``timeout``; otherwise it keeps trying in
        the background and frames appear once the camera is plugged in. All device work happens on
        the capture thread."""
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="camera")
        self._thread.start()
        deadline = time.monotonic() + timeout
        while self._frame is None and time.monotonic() < deadline:
            time.sleep(0.02)
        return self._frame is not None

    def _report(self, text: str) -> None:
        if self._on_change:
            try:
                self._on_change(text)
            except Exception:  # noqa: BLE001 - logging must not stop capture
                pass

    def reconnect(self) -> None:
        """Close and open the camera again (asked for by voice, or a picture that stopped moving)."""
        self._reset.set()

    def _sample(self, frame: np.ndarray) -> np.ndarray:
        """A few hundred pixels, to tell a stuck picture from a live one cheaply (~0.05 ms)."""
        return cv2.resize(frame, (64, 36), interpolation=cv2.INTER_NEAREST)

    def _loop(self) -> None:
        failing_since: float | None = None
        first = True
        rate: list | None = None  # [frames seen, start time] while measuring the frame rate after a connect
        sample, same_since, n = None, None, 0  # stuck-picture check
        while self._running:
            if self._reset.is_set():
                self._reset.clear()
                if self._cap is not None:
                    self._cap.release()
                    self._cap = None
                    first = False
                sample, same_since = None, None
                self._report(f"카메라 다시 연결: {self.name or self.index}")
            cap = self._cap
            if cap is None:
                if not first:
                    time.sleep(1.0)
                if self._running and self._connect():
                    if not first:
                        self.reconnects += 1
                    self._report(f"카메라 연결됨: {self.name or self.index} (index {self.index}, {self.format})")
                    rate = [0, 0.0]
                first = False
                continue
            ok, frame = cap.read()
            if ok:
                turn = ROTATIONS.get(self.rotate)
                if turn is not None:  # ~1 ms at 1080p
                    frame = cv2.rotate(frame, turn)
                failing_since = None
                n += 1
                if n % self.FROZEN_EVERY == 0:
                    s = self._sample(frame)
                    if sample is not None and s.shape == sample.shape and np.array_equal(s, sample):
                        same_since = same_since or time.monotonic()
                        if time.monotonic() - same_since > self.FROZEN_S:
                            self._report(f"카메라 화면 멈춤: {self.name or self.index} - 다시 연결합니다")
                            self._reset.set()
                            continue
                    else:
                        same_since = None
                    sample = s
                with self._lock:
                    self._frame, self._frame_time = frame, time.monotonic()
                    self._recent.append(frame)
                    self.frame_id += 1
                    self._fresh.notify_all()
                if rate is not None:  # DirectShow reports no rate until frames flow: count them once
                    rate[0] += 1
                    if rate[0] == self.RATE_SKIP:  # the first frames after opening come unevenly
                        rate[1] = time.monotonic()
                    elif rate[0] > self.RATE_SKIP and time.monotonic() - rate[1] >= self.RATE_S:
                        fps = (rate[0] - self.RATE_SKIP) / (time.monotonic() - rate[1])
                        self._report(self._rate_text(fps, cap.get(cv2.CAP_PROP_FPS)))
                        rate = None
                continue
            failing_since = failing_since or time.monotonic()
            if time.monotonic() - failing_since > self.GIVE_UP_S:
                cap.release()
                self._cap, failing_since = None, None
                self._report(f"카메라 끊김: {self.name or self.index} - 다시 연결을 기다립니다")
            else:
                time.sleep(0.05)
        if self._cap is not None:
            self._cap.release()
            self._cap = None

    @property
    def connected(self) -> bool:
        return self.frame_age() <= self.STALE_S

    def snapshot(self) -> np.ndarray | None:
        """Latest frame, or None when there is none recent (camera unplugged or reconnecting)."""
        with self._lock:
            if self._frame is None or time.monotonic() - self._frame_time > self.STALE_S:
                return None
            return self._frame.copy()

    def latest(self) -> tuple[np.ndarray | None, int]:
        """(latest frame, its frame_id) without copying, for the live view; the frame must only be
        read (every capture is a new array, so it never changes underneath). None when stale."""
        with self._lock:
            if self._frame is None or time.monotonic() - self._frame_time > self.STALE_S:
                return None, self.frame_id
            return self._frame, self.frame_id

    def wait_frame(self, after: int, timeout: float = 0.2) -> tuple[np.ndarray | None, int]:
        """latest(), once a frame newer than ``after`` has come (or ``timeout`` passed): lets a viewer
        follow the camera frame by frame without polling."""
        with self._fresh:
            self._fresh.wait_for(lambda: self.frame_id != after, timeout)
        return self.latest()

    def recent_frames(self, n: int = 8) -> list[np.ndarray]:
        """The last few frames, oldest first (cheap: no copies); [] when the camera is gone.
        ``average_still`` turns them into one cleaner picture when a photo is actually sent."""
        with self._lock:
            if self._frame is None or time.monotonic() - self._frame_time > self.STALE_S:
                return []
            return list(self._recent)[-n:]

    def frame_age(self) -> float:
        return time.monotonic() - self._frame_time if self._frame_time else float("inf")

    def close(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2)


def read_image(path) -> np.ndarray | None:
    """cv2.imread can't open non-ASCII (Korean) paths on Windows; decode from bytes instead."""
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
    except OSError:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def jpeg_size(jpeg: bytes) -> tuple[int, int]:
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    return img.shape[1], img.shape[0]


def encode_jpeg(frame: np.ndarray, max_long_edge: int = 1280, quality: int = 92) -> bytes:
    """Downscale and compress for upload (FR-17). Image tokens follow the pixel size only, so the
    size limit saves tokens while the JPEG itself can be good: quality 92 with full color resolution
    (4:4:4; the usual 4:2:0 halves it, which smears thin color stripes such as resistor bands).
    Measured on a 1280-wide desk photo against q85 4:2:0: fine detail 33.1 -> 37.5 dB PSNR, 165 -> 320 KB."""
    h, w = frame.shape[:2]
    scale = max_long_edge / max(h, w)
    if scale < 1:
        frame = cv2.resize(frame, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality,
                                           cv2.IMWRITE_JPEG_SAMPLING_FACTOR, cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444])
    if not ok:
        raise RuntimeError("JPEG encoding failed")
    return buf.tobytes()
