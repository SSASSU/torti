"""Object tracking (FR-89a): the command, the view following a box, and the tracker on a moving part."""

import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from torti.closeup import Zoom  # noqa: E402
from torti.intent import match_command, match_track  # noqa: E402
from torti.track import MODEL_DIR, MODELS, BoxTracker, Follower  # noqa: E402


@pytest.mark.parametrize("text,want", [
    ("이 IC 따라가", ("start", "IC")),
    ("보드의 IC 따라가 줘", ("start", "보드의 IC")),
    ("아두이노를 추적해", ("start", "아두이노")),
    ("인두 트래킹 걸어줘", ("start", "인두")),
    ("R3 쪽 따라가줘", ("start", "R3")),
    ("이거 따라가", ("start", None)),
    ("빵판 추적 좀 해볼까?", ("start", "빵판")),
    ("보드 따라가 볼래?", ("start", "보드")),
    ("추적 꺼", ("stop", None)),
    ("트래킹 그만", ("stop", None)),
    ("그만 따라가", ("stop", None)),
    ("따라가지 마", ("stop", None)),
    ("따라가고 있어?", None),
    ("이거 잘 따라가는 거 맞아?", None),
    ("이 저항 몇 옴이야", None),
    ("그만", None),
])
def test_match_track(text, want):
    assert match_track(text) == want


def test_stop_tracking_is_not_the_stop_command():
    # "트래킹 그만" also contains "그만": the engine checks tracking first, so it must match there
    assert match_command("트래킹 그만") == "stop"
    assert match_track("트래킹 그만") == ("stop", None)


def test_full_to_view_round_trip():
    z = Zoom()
    z.zoom_at(2.0, 0.25, 0.25)
    box = (0.2, 0.2, 0.3, 0.3)
    v = z.full_to_view(box)
    assert z.view_to_full(v) == pytest.approx(box)
    assert z.full_to_view((0.9, 0.9, 0.95, 0.95)) is None  # outside the zoomed view


def test_follow_moves_only_when_off_center():
    z = Zoom()
    assert not z.follow((0.8, 0.8, 0.9, 0.9))  # not zoomed: the whole frame is shown anyway
    z.zoom_at(2.0)
    assert not z.follow((0.45, 0.45, 0.55, 0.55))  # centered
    cx = z.cx
    for _ in range(20):
        z.follow((0.7, 0.45, 0.8, 0.55))
    assert cx < z.cx <= 0.75 and abs(z.cx - 0.75) <= 0.25 / z.factor + 1e-6


models = pytest.mark.skipif(not all((MODEL_DIR / n).exists() for k in MODELS for n in MODELS[k]),
                            reason="tracker models not downloaded (.cache/trackers)")


def _frames(n: int, step: int = 6) -> list[np.ndarray]:
    import cv2
    rng = np.random.default_rng(0)
    base = (rng.random((540, 960, 3)) * 60).astype(np.uint8)
    out = []
    for i in range(n):
        img = base.copy()
        x = 300 + i * step
        cv2.rectangle(img, (x, 250), (x + 50, 290), (40, 200, 240), -1)
        cv2.putText(img, "IC", (x + 10, 280), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 2)
        out.append(img)
    return out


@models
@pytest.mark.parametrize("kind", ["vit", "nano"])
def test_box_tracker_follows_a_moving_part(kind):
    frames = _frames(30)
    t = BoxTracker(kind)
    t.init(frames[0], (300 / 960, 250 / 540, 350 / 960, 290 / 540))
    for f in frames[1:]:
        box, score = t.update(f)
    assert box is not None and score > 0.4
    assert box[0] * 960 == pytest.approx(300 + 29 * 6, abs=8)


@models
def test_vit_score_drops_when_covered():
    # why ViT is the default: its score tells a covered part from a followed one (NanoTrack's doesn't)
    import cv2
    frames = _frames(20)
    t = BoxTracker("vit")
    t.init(frames[0], (300 / 960, 250 / 540, 350 / 960, 290 / 540))
    for f in frames[1:]:
        _, following = t.update(f)
    hand = frames[19].copy()
    cv2.rectangle(hand, (380, 200), (520, 340), (120, 150, 190), -1)
    _, covered = t.update(hand)
    assert following > 0.4 > 0.3 > covered


class FakeCamera:
    """Hands out prepared frames one by one, like Camera.wait_frame."""

    def __init__(self, frames):
        self.frames, self.i = frames, 0
        self.cv = threading.Condition()

    def latest(self):
        return self.frames[min(self.i, len(self.frames) - 1)], self.i

    def wait_frame(self, after, timeout=0.2):
        time.sleep(0.005)
        with self.cv:
            if self.i < len(self.frames) - 1:
                self.i += 1
        return self.latest()


@models
def test_follower_reports_and_loses():
    frames = _frames(20)
    blank = [np.zeros_like(frames[0])] * 40  # the part disappears (covered)
    cam = FakeCamera(frames + blank)
    updates, lost = [], threading.Event()
    f = Follower(cam, on_update=updates.append, on_lost=lambda tr: lost.set(), fps=200, lost_frames=4)
    f.start(frames[0], (300 / 960, 250 / 540, 350 / 960, 290 / 540), "IC")
    assert lost.wait(5)
    seen = [u for u in updates if not u.lost]
    assert seen and seen[-1].label == "IC"
    assert f.track.lost and f.active  # waits for a reseed with the last box kept
    f.reseed(frames[19], (414 / 960, 250 / 540, 464 / 960, 290 / 540))
    assert not f.track.lost
    f.stop()
    assert not f.active and f.track is None


@models
def test_follower_finds_the_part_again_by_its_look():
    # the part leaves the picture and comes back elsewhere: found locally, no Claude needed
    frames = _frames(10)
    rng = np.random.default_rng(0)
    empty = (rng.random((540, 960, 3)) * 60).astype(np.uint8)
    back = empty.copy()
    back[100:140, 700:750] = frames[0][250:290, 300:350]
    cam = FakeCamera(frames + [empty] * 30 + [back] * 200)
    lost, found = threading.Event(), []
    f = Follower(cam, on_lost=lambda tr: lost.set(), on_found=lambda tr, s, c: found.append((tr, s)),
                 fps=200, lost_frames=4, search_s=0.01)
    f.start(frames[0], (300 / 960, 250 / 540, 350 / 960, 290 / 540), "IC")
    assert lost.wait(5)
    deadline = time.monotonic() + 5
    while not found and time.monotonic() < deadline:
        time.sleep(0.01)
    f.stop()
    assert found and found[0][1] >= 0.7
    assert found[0][0].box[0] * 960 == pytest.approx(700, abs=6)
    assert found[0][0].box[1] * 540 == pytest.approx(100, abs=6)


@models
def test_a_lookalike_in_other_colors_is_not_taken_for_the_part():
    # same shape, other colors: shape matching alone took such an object for a lost battery
    from torti.track import Appearance
    frames = _frames(1)
    look = Appearance(frames[0], (300 / 960, 250 / 540, 350 / 960, 290 / 540))
    _, shape, color = look.find(frames[0])
    assert shape > 0.95 and color > 0.95
    rng = np.random.default_rng(1)
    other = (rng.random((540, 960, 3)) * 60).astype(np.uint8)
    other[100:140, 700:750] = frames[0][250:290, 300:350][:, :, ::-1]  # blue instead of yellow
    _, shape, color = look.find(other)
    assert shape > 0.7 and color < 0.8
