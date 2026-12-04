"""Startup order: the camera starts first, so the live view is up while the CLI check and the
speech model take their seconds."""

import types

import torti.engine as eng
from torti.config import Settings


def _fake_load(monkeypatch, tmp_path, frame_after_wait):
    calls = []

    class FakeCam:
        def __init__(self, want, on_change=None) -> None:
            self.rotate = 0

        def open(self, timeout=5.0):
            calls.append(("camera.open", timeout))
            return False

        def wait_frame(self, after, timeout=0.2):
            calls.append(("camera.wait", timeout))
            return (object() if frame_after_wait else None), int(frame_after_wait)

    class FakeStt:
        model_name, device, compute_type = "m", "cpu", "int8"

        def __init__(self, *a, **k) -> None:
            calls.append(("stt",))

        def warmup(self) -> float:
            return 0.0

    def fake_cli():
        calls.append(("cli",))
        return {"ok": True, "version": "test", "plan": "pro"}

    monkeypatch.setenv("TORTI_DATA", str(tmp_path))
    monkeypatch.setattr(eng, "Camera", FakeCam)
    monkeypatch.setattr(eng, "check_cli", fake_cli)
    monkeypatch.setattr(eng, "WhisperStt", FakeStt)
    monkeypatch.setattr(eng, "Earcons", lambda *a, **k: None)
    monkeypatch.setattr(eng, "find_device", lambda *a, **k: None)
    monkeypatch.setattr(eng, "Recorder", lambda *a, **k: types.SimpleNamespace(device_name="mic"))
    monkeypatch.setattr(eng, "Pointer", lambda *a, **k: None)
    monkeypatch.setattr(eng, "Inspector", lambda *a, **k: None)
    monkeypatch.setattr(eng, "History", lambda d: types.SimpleNamespace(dir=d))
    monkeypatch.setattr(eng, "SapiTts", lambda **k: types.SimpleNamespace(voice_name="sapi"))
    logs = []
    engine = eng.Engine(Settings(tts_engine="sapi"), lambda kind, data: logs.append((kind, data)))
    engine.load(open_camera=True)
    return calls, logs, engine


def test_camera_starts_before_the_slow_parts(monkeypatch, tmp_path):
    calls, logs, engine = _fake_load(monkeypatch, tmp_path, frame_after_wait=True)
    names = [c[0] for c in calls]
    assert names.index("camera.open") < names.index("cli") < names.index("stt") < names.index("camera.wait")
    assert ("camera.open", 0) in calls  # started, not waited for
    wait = next(c for c in calls if c[0] == "camera.wait")
    assert 0 <= wait[1] <= 5.0  # what is left of the 5 s the first frame may take
    assert engine.camera is not None
    assert not any("카메라 아직 없음" in str(d) for _, d in logs)


def test_missing_camera_is_reported_once_loading_is_done(monkeypatch, tmp_path):
    _, logs, engine = _fake_load(monkeypatch, tmp_path, frame_after_wait=False)
    assert engine.camera is not None  # keeps trying in the background
    assert any("카메라 아직 없음" in str(d) for _, d in logs)
