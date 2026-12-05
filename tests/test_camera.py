import time

import numpy as np

from torti.camera import Camera


def test_snapshot_drops_stale_frame():
    cam = Camera("test")
    assert cam.snapshot() is None and not cam.connected
    cam._frame, cam._frame_time = np.zeros((4, 4, 3), np.uint8), time.monotonic()
    assert cam.snapshot() is not None and cam.connected
    cam._frame_time -= Camera.STALE_S + 0.5  # camera unplugged: last frame is old
    assert cam.snapshot() is None and not cam.connected


def test_gui_and_engine_import():  # catches syntax errors in modules the unit tests don't touch
    import torti.engine  # noqa: F401
    import torti.gui  # noqa: F401


def test_average_still_skips_moving_frames():
    import cv2

    from torti.closeup import average_still

    rng = np.random.default_rng(0)
    scene = cv2.resize(rng.integers(60, 200, (54, 96, 3)).astype(np.uint8), (960, 540)).astype(np.float32)
    noisy = [np.clip(scene + rng.normal(0, 8, scene.shape), 0, 255).astype(np.uint8) for _ in range(6)]
    moved = np.roll(noisy[0], 200, axis=1)  # a hand moved through the picture
    out, n = average_still([moved, *noisy])
    assert n == 6  # the moved frame is left out
    assert np.abs(out.astype(np.float32) - scene).mean() < np.abs(noisy[-1].astype(np.float32) - scene).mean() * 0.6
    out, n = average_still([noisy[0]])
    assert n == 1


def test_for_model_enlarges_small_crops():
    import cv2

    from torti.closeup import for_model

    small = np.zeros((180, 320, 3), np.uint8)
    img = cv2.imdecode(np.frombuffer(for_model(small), np.uint8), cv2.IMREAD_COLOR)
    assert img.shape[:2] == (720, 1280)
    tiny = np.zeros((50, 80, 3), np.uint8)  # at most 4x
    assert cv2.imdecode(np.frombuffer(for_model(tiny), np.uint8), cv2.IMREAD_COLOR).shape[:2] == (200, 320)


def test_format_text_flags_compressed_video():
    from torti.camera import format_text, fourcc_text

    assert fourcc_text(0x32595559) == "YUY2"  # what CAP_PROP_FOURCC returns for YUY2
    assert format_text("YUY2", 1920, 1080, 60.0) == "YUY2 1920x1080 60fps 무압축"
    assert format_text("YUY2", 1920, 1080, -1.0) == "YUY2 1920x1080 무압축"  # rate unknown before frames
    assert "압축 영상" in format_text("MJPG", 1920, 1080, 30.0)


def test_wait_frame_returns_a_newer_frame_or_times_out():
    import threading

    cam = Camera("test")
    assert cam.wait_frame(cam.frame_id, timeout=0.05) == (None, 0)  # nothing yet: gives up quietly

    def deliver():
        time.sleep(0.05)
        with cam._lock:
            cam._frame, cam._frame_time = np.ones((2, 2, 3), np.uint8), time.monotonic()
            cam.frame_id += 1
            cam._fresh.notify_all()

    threading.Thread(target=deliver).start()
    t0 = time.monotonic()
    frame, frame_id = cam.wait_frame(0, timeout=2.0)
    assert frame_id == 1 and frame is not None and time.monotonic() - t0 < 1.0  # woken, not timed out


def test_preview_qimage_fits_and_owns_its_pixels():
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from torti.gui import preview_qimage, qimage_array

    QApplication.instance() or QApplication([])
    frame = np.zeros((1080, 1920, 3), np.uint8)
    frame[:, :, 2] = 200  # red in BGR
    img, stretch = preview_qimage(frame, 1479.0, 900.0)
    assert (img.width(), img.height()) == (1920, 1080)  # shrinking a little is left to the GPU
    assert abs(stretch - 1479 / 1920) < 0.01  # drawn this much smaller, aspect kept, fitted to the width
    small, stretch = preview_qimage(frame, 640.0, 400.0)  # below half size: area-averaged here
    assert (small.width(), small.height(), stretch) == (640, 360, 1.0)
    del frame  # the picture must not point into the frame's memory
    px = qimage_array(img)[10, 10]
    assert tuple(px) == (0, 0, 200, 255)  # BGRA order, opaque (RGB32 needs alpha 0xFF)
    same, stretch = preview_qimage(np.full((54, 96, 3), 7, np.uint8), 96, 54)  # no scaling: still a real copy
    assert qimage_array(same)[0, 0, 0] == 7 and stretch == 1.0
    crop = np.full((1080, 1920, 3), 9, np.uint8)[100:500, 200:900]  # a zoom crop is a strided view
    img, _ = preview_qimage(crop, 1400, 800)
    assert (img.width(), img.height()) == (1400, 800) and qimage_array(img)[799, 1399, 0] == 9


def test_preview_qimage_leaves_big_stretches_to_the_view():
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from torti.gui import PAINT_STRETCH_PX, preview_qimage

    QApplication.instance() or QApplication([])
    frame = np.zeros((1080, 1920, 3), np.uint8)
    img, stretch = preview_qimage(frame, 3600, 1900)  # full-screen view on a 4K monitor
    assert 3377 * 1900 > PAINT_STRETCH_PX
    assert (img.width(), img.height()) == (1920, 1080)  # the frame's own pixels
    assert abs(stretch - 1900 / 1080) < 0.01  # the view draws it this much bigger, smoothly


def test_encode_jpeg_keeps_full_color_resolution():
    from torti.camera import encode_jpeg

    frame = np.zeros((1080, 1920, 3), np.uint8)
    frame[:, ::4] = (0, 0, 255)  # thin red stripes, like resistor bands
    jpeg = encode_jpeg(frame)
    sof = jpeg.index(b"\xff\xc0")  # baseline frame header: per component id, sampling factors, table
    height, width = int.from_bytes(jpeg[sof + 5:sof + 7], "big"), int.from_bytes(jpeg[sof + 7:sof + 9], "big")
    assert (width, height) == (1280, 720)  # long edge limit: what the image tokens depend on
    components = jpeg[sof + 9]
    factors = [jpeg[sof + 10 + 3 * i + 1] for i in range(components)]
    assert components == 3 and factors == [0x11, 0x11, 0x11]  # 4:4:4, no chroma subsampling


def test_zoom_minimap_draws_reuses_and_skips_small_views():
    import cv2

    from torti.gui import draw_zoom_hud, zoom_thumb

    full = np.zeros((1080, 1920, 3), np.uint8)
    full[:, 960:] = 200  # right half bright
    view = np.zeros((831, 1479, 4), np.uint8)  # a preview QImage's pixels (BGRA)
    thumb = draw_zoom_hud(view, full, (0.25, 0.25, 0.75, 0.75), 2.0)
    assert thumb is not None and thumb.shape == (166, 295, 3)
    ref = cv2.resize(full, (295, 166), interpolation=cv2.INTER_AREA)
    assert np.abs(thumb.astype(int) - ref.astype(int)).max() <= 2  # two-step shrink = area average
    assert view[-20, -20, 3] == 255 and view[-20, -20, 0] > 100  # drawn, opaque, bright right half
    again = draw_zoom_hud(view, full, (0.5, 0.5, 1.0, 1.0), 2.0, thumb)
    assert again is thumb  # reused, not made again
    assert draw_zoom_hud(np.zeros((80, 130, 4), np.uint8), full, (0, 0, 1, 1), 1.5) is None  # no room for 120 px
    assert zoom_thumb(cv2.rotate(full, cv2.ROTATE_90_CLOCKWISE), 120, 213).shape == (213, 120, 3)


def test_camera_held_by_another_program_is_named(monkeypatch):
    import cv2

    import torti.camera as camera

    class FakeCapture:
        free = False

        def __init__(self, *a) -> None:
            pass

        def isOpened(self):  # noqa: N802 - OpenCV's name
            return FakeCapture.free

        def release(self) -> None:
            pass

        def set(self, *a) -> bool:
            return True

        def get(self, prop):
            return {cv2.CAP_PROP_FOURCC: 0x32595559, cv2.CAP_PROP_FRAME_WIDTH: 1920,
                    cv2.CAP_PROP_FRAME_HEIGHT: 1080}.get(prop, -1)

    monkeypatch.setattr(camera, "list_cameras", lambda: ["EƖgato Virtual Camera", "Elgato Facecam MK.2"])
    monkeypatch.setattr(camera.cv2, "VideoCapture", FakeCapture)
    reports = []
    cam = camera.Camera(on_change=reports.append)
    assert not cam._connect() and not cam._connect()  # listed, but another program holds it
    assert cam.problem == camera.CAMERA_BUSY and cam.name == "Elgato Facecam MK.2"
    assert len(reports) == 1 and "Camera Hub" in reports[0]  # said once, not every second
    FakeCapture.free = True
    assert cam._connect() and cam.problem is None and cam.format.startswith("YUY2 1920x1080")
    monkeypatch.setattr(camera, "list_cameras", lambda: ["EƖgato Virtual Camera"])  # unplugged
    cam.name = None
    assert not cam._connect() and cam.problem is None


def _rate_reports(monkeypatch, period: float, nominal: float) -> list[str]:
    import cv2

    import torti.camera as camera

    class FakeCapture:
        def __init__(self, *a) -> None:
            pass

        def isOpened(self):  # noqa: N802 - OpenCV's name
            return True

        def release(self) -> None:
            pass

        def set(self, *a) -> bool:
            return True

        def get(self, prop):
            return {cv2.CAP_PROP_FOURCC: 0x32595559, cv2.CAP_PROP_FRAME_WIDTH: 64,
                    cv2.CAP_PROP_FRAME_HEIGHT: 36, cv2.CAP_PROP_FPS: nominal}.get(prop, -1)

        def read(self):
            time.sleep(period)
            return True, np.zeros((36, 64, 3), np.uint8)

    monkeypatch.setattr(camera.cv2, "VideoCapture", FakeCapture)
    monkeypatch.setattr(camera.Camera, "RATE_SKIP", 3)
    monkeypatch.setattr(camera.Camera, "RATE_S", 0.4)
    reports = []
    cam = camera.Camera(index=0, on_change=reports.append)
    assert cam.open(timeout=2.0)
    deadline = time.monotonic() + 5
    while not any("실측" in r for r in reports) and time.monotonic() < deadline:
        time.sleep(0.05)
    cam.close()
    return reports


def test_camera_reports_its_measured_frame_rate(monkeypatch):
    reports = _rate_reports(monkeypatch, period=1 / 50, nominal=50)
    measured = [r for r in reports if "실측" in r]
    assert len(measured) == 1 and "YUY2 64x36" in measured[0] and "무압축" in measured[0]
    fps = int(measured[0].split("YUY2 64x36 ")[1].split("fps")[0])
    assert 35 <= fps <= 52 and "조명" not in measured[0]  # no hint when the mode's rate is met


def test_camera_explains_a_rate_below_its_mode(monkeypatch):
    reports = _rate_reports(monkeypatch, period=1 / 20, nominal=60)
    measured = [r for r in reports if "실측" in r]
    assert len(measured) == 1 and "60fps" in measured[0] and "조명" in measured[0]


def _fake_capture(cv2, frames):
    """A capture whose read() hands out ``frames()`` every 5 ms; counts how often it was opened."""
    class FakeCapture:
        opened = 0

        def __init__(self, *a) -> None:
            FakeCapture.opened += 1

        def isOpened(self):  # noqa: N802 - OpenCV's name
            return True

        def release(self) -> None:
            pass

        def set(self, *a) -> bool:
            return True

        def get(self, prop):
            return {cv2.CAP_PROP_FOURCC: 0x32595559, cv2.CAP_PROP_FRAME_WIDTH: 64,
                    cv2.CAP_PROP_FRAME_HEIGHT: 36, cv2.CAP_PROP_FPS: 60}.get(prop, -1)

        def read(self):
            time.sleep(0.005)
            return True, frames()

    return FakeCapture


def _wait(cond, seconds=5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.02)
    return cond()


def test_camera_reconnects_when_asked(monkeypatch):
    import cv2

    import torti.camera as camera

    rng = np.random.default_rng(0)
    fake = _fake_capture(cv2, lambda: rng.integers(0, 255, (36, 64, 3), np.uint8))
    monkeypatch.setattr(camera.cv2, "VideoCapture", fake)
    reports = []
    cam = camera.Camera(index=0, on_change=reports.append)
    assert cam.open(timeout=2.0)
    cam.reconnect()
    assert _wait(lambda: fake.opened == 2 and cam.connected)
    cam.close()
    assert cam.reconnects == 1 and any("다시 연결" in r for r in reports)


def test_camera_reconnects_a_stuck_picture(monkeypatch):
    import cv2

    import torti.camera as camera

    rng = np.random.default_rng(0)
    stuck = np.full((36, 64, 3), 90, np.uint8)
    start = time.monotonic()
    # live noise for 0.3 s, then the same picture over and over (a stuck driver)
    fake = _fake_capture(cv2, lambda: rng.integers(0, 255, (36, 64, 3), np.uint8)
                         if time.monotonic() - start < 0.3 else stuck)
    monkeypatch.setattr(camera.cv2, "VideoCapture", fake)
    monkeypatch.setattr(camera.Camera, "FROZEN_S", 0.3)
    monkeypatch.setattr(camera.Camera, "FROZEN_EVERY", 5)
    reports = []
    cam = camera.Camera(index=0, on_change=reports.append)
    assert cam.open(timeout=2.0)
    assert _wait(lambda: fake.opened >= 2)
    cam.close()
    assert any("멈춤" in r for r in reports)
