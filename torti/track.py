"""Object tracking (FR-89a): Claude finds and names a part once, Torti follows it locally.

Only runs while asked ("이 IC 따라가" ... "추적 꺼"), so it costs nothing otherwise.
The tracker is OpenCV's ViT tracker (0.7 MB model): per frame it looks only at a window around the
last box, so a 1080p frame costs ~7 ms of one core, no more than a half-size one. Its score drops
when the part is covered or gone (~0.6 following, ~0.1 lost on a synthetic test); NanoTrack costs
the same but stays at 0.7-0.99 on a covering hand and follows the hand instead, so it can't tell
when to ask Claude again. Models are in ``.cache/trackers`` (downloaded once, see ``MODELS``).
"""

from __future__ import annotations

import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from . import CACHE

MODEL_DIR = CACHE / "trackers"
MODELS = {
    "nano": {
        "nanotrack_backbone_sim.onnx":
            "https://raw.githubusercontent.com/HonglinChu/SiamTrackers/master/NanoTrack/models/nanotrackv2/nanotrack_backbone_sim.onnx",
        "nanotrack_head_sim.onnx":
            "https://raw.githubusercontent.com/HonglinChu/SiamTrackers/master/NanoTrack/models/nanotrackv2/nanotrack_head_sim.onnx",
    },
    "vit": {
        "object_tracking_vittrack_2023sep.onnx":
            "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/object_tracking_vittrack/object_tracking_vittrack_2023sep.onnx",
    },
}

Box = tuple[float, float, float, float]  # x1, y1, x2, y2 as fractions of the full frame


def ensure_models(kind: str) -> dict[str, Path]:
    """Model files for ``kind``, downloaded into the project cache if missing."""
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, url in MODELS[kind].items():
        path = MODEL_DIR / name
        if not path.exists() or path.stat().st_size < 10_000:
            tmp = path.with_suffix(".part")
            urllib.request.urlretrieve(url, tmp)
            tmp.replace(path)
        out[name] = path
    return out


def create(kind: str = "vit"):
    files = ensure_models(kind)
    if kind == "nano":
        p = cv2.TrackerNano_Params()
        p.backbone = str(files["nanotrack_backbone_sim.onnx"])
        p.neckhead = str(files["nanotrack_head_sim.onnx"])
        return cv2.TrackerNano_create(p)
    if kind == "vit":
        p = cv2.TrackerVit_Params()
        p.net = str(files["object_tracking_vittrack_2023sep.onnx"])
        return cv2.TrackerVit_create(p)
    raise ValueError(kind)


def _to_px(box: Box, w: int, h: int) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = box
    x, y = round(x1 * w), round(y1 * h)
    return x, y, max(round((x2 - x1) * w), 2), max(round((y2 - y1) * h), 2)


def _to_frac(rect, w: int, h: int) -> Box:
    x, y, bw, bh = rect
    return (min(max(x / w, 0.0), 1.0), min(max(y / h, 0.0), 1.0),
            min(max((x + bw) / w, 0.0), 1.0), min(max((y + bh) / h, 0.0), 1.0))


class BoxTracker:
    """One box on a frame sequence. ``scale`` shrinks frames first (1.0: full resolution)."""

    def __init__(self, kind: str = "vit", scale: float = 1.0) -> None:
        self.kind, self.scale = kind, scale
        self._t = None

    def _prep(self, frame: np.ndarray) -> np.ndarray:
        if self.scale >= 0.999:
            return frame
        return cv2.resize(frame, None, fx=self.scale, fy=self.scale, interpolation=cv2.INTER_AREA)

    def init(self, frame: np.ndarray, box: Box) -> None:
        img = self._prep(frame)
        self._t = create(self.kind)
        self._t.init(img, _to_px(box, img.shape[1], img.shape[0]))

    def update(self, frame: np.ndarray) -> tuple[Box | None, float]:
        """(box, score 0..1); box None when the tracker reports failure."""
        img = self._prep(frame)
        ok, rect = self._t.update(img)
        score = float(self._t.getTrackingScore())
        return (_to_frac(rect, img.shape[1], img.shape[0]) if ok else None), score


class Appearance:
    """What the part looked like when it was found, to find it again locally after the tracker lost
    it (it left the picture, a hand covered it): grayscale template matching at a few sizes on a
    640-px-wide frame, then the colors of the best match compared with the part's. Cheap and free,
    unlike asking Claude; it misses a part that was turned over or rotated a lot (left to Claude).

    Shape alone is not enough: with a small battery gone from the picture, another object matched
    0.73 (the battery itself, held in a hand, 0.64). On desk photos the part's own colors correlated
    0.97-1.00 and the best wrong match's 0.03-0.55, a wrong shape match of 0.74 included."""

    WORK = 640  # frame width searched
    SIZES = (0.8, 0.9, 1.0, 1.12, 1.25)  # the part may have come back nearer or farther

    def __init__(self, frame: np.ndarray, box: Box) -> None:
        self.k = self.WORK / frame.shape[1]
        small = self._small(frame)
        x, y, w, h = _to_px(box, small.shape[1], small.shape[0])
        crop = small[y:y + h, x:x + w]
        self.tpl = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        self.hist = self._hist(crop)

    def _small(self, frame: np.ndarray) -> np.ndarray:
        return cv2.resize(frame, None, fx=self.k, fy=self.k, interpolation=cv2.INTER_AREA)

    @staticmethod
    def _hist(bgr: np.ndarray) -> np.ndarray:
        """Hue-saturation histogram (18x8), normalized: colors regardless of where they are."""
        h = cv2.calcHist([cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)], [0, 1], None, [18, 8], [0, 180, 0, 256])
        return cv2.normalize(h, h, 1, 0, cv2.NORM_L1)

    def find(self, frame: np.ndarray) -> tuple[Box, float, float] | None:
        """Best shape match on ``frame``: (box, shape score -1..1, color correlation -1..1), or None
        if the part is too small to search for."""
        if min(self.tpl.shape) < 8:
            return None
        small = self._small(frame)
        g = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        best = None
        for s in self.SIZES:
            t = cv2.resize(self.tpl, None, fx=s, fy=s, interpolation=cv2.INTER_AREA) if s != 1.0 else self.tpl
            th, tw = t.shape
            if th >= g.shape[0] or tw >= g.shape[1] or min(th, tw) < 8:
                continue
            _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(g, t, cv2.TM_CCOEFF_NORMED))
            if best is None or score > best[1]:
                best = ((x, y, tw, th), float(score))
        if best is None:
            return None
        (x, y, tw, th), score = best
        color = cv2.compareHist(self.hist, self._hist(small[y:y + th, x:x + tw]), cv2.HISTCMP_CORREL)
        return _to_frac((x, y, tw, th), g.shape[1], g.shape[0]), score, float(color)

    def color(self, frame: np.ndarray, box: Box) -> float:
        """Color correlation of ``box`` on ``frame`` with the part (-1..1)."""
        small = self._small(frame)
        x, y, w, h = _to_px(box, small.shape[1], small.shape[0])
        crop = small[y:y + h, x:x + w]
        if crop.size == 0:
            return -1.0
        return float(cv2.compareHist(self.hist, self._hist(crop), cv2.HISTCMP_CORREL))


@dataclass
class Track:
    label: str
    box: Box
    score: float
    lost: bool  # the tracker lost it; ``box`` is where it was last seen


class Follower:
    """Follows one target on a running ``Camera`` in its own thread, at most ``fps`` updates/s.

    ``on_update(track)`` after every update; ``on_lost(track)`` once when the score stays below
    ``lost_score`` for ``lost_frames`` updates. The box then stays where it was while the part is
    searched for on the whole frame: by ``finder`` (``refind.GpuFinder``, every frame, ~0.1 s each)
    when it is ready, a box ``gpu_margin`` above a wrong answer's level and ``gpu_color`` in color;
    and by its ``Appearance`` every ``search_s``, a match of ``match_score`` or better in shape and
    ``color_score`` in color. Either starts tracking there again and calls ``on_found(track, why)``.
    ``reseed`` (a box Claude found) does the same from outside.

    GPU thresholds from synthetic desk photos (``spike/refind_gpu.py``): the part turned or scaled
    scored 0.04-0.11 above the best wrong box with the part gone, colors 0.80-1.00 vs 0.34-0.67.
    """

    def __init__(self, camera, on_update=None, on_lost=None, on_found=None, kind: str = "vit",
                 scale: float = 1.0, fps: float = 20.0, lost_score: float = 0.3, lost_frames: int = 6,
                 search_s: float = 0.3, match_score: float = 0.7, color_score: float = 0.8,
                 finder=None, gpu_margin: float = 0.03, gpu_color: float = 0.75) -> None:
        self.camera, self.on_update, self.on_lost, self.on_found = camera, on_update, on_lost, on_found
        self.finder, self.gpu_margin, self.gpu_color = finder, gpu_margin, gpu_color
        self.kind, self.scale, self.fps = kind, scale, fps
        self.lost_score, self.lost_frames = lost_score, lost_frames
        self.search_s, self.match_score, self.color_score = search_s, match_score, color_score
        self.track: Track | None = None
        self.cpu_s = 0.0  # tracker CPU time while following, for the log
        self.search_cpu_s = 0.0  # local search CPU time while lost
        self.updates = self.searches = 0
        self.best_match = 0.0  # best local shape match since the part was lost, for the log
        self.best_color = -1.0  # color correlation at that match
        self.gpu_searches = 0
        self.best_gpu = (-1.0, -1.0)  # best GPU margin since the part was lost, and its color
        self._tracker: BoxTracker | None = None
        self._look: Appearance | None = None
        self._searched = 0.0
        self._low = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, frame: np.ndarray, box: Box, label: str) -> None:
        self.stop()
        self.cpu_s = self.search_cpu_s = 0.0
        self.updates = self.searches = self.gpu_searches = 0
        self._seed(frame, box, label)
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="tracker", daemon=True)
        self._thread.start()

    def _seed(self, frame: np.ndarray, box: Box, label: str, look: bool = True, add: bool = False) -> None:
        tracker = BoxTracker(self.kind, self.scale)
        tracker.init(frame, box)
        appearance = Appearance(frame, box) if look else None
        if look and self.finder is not None:
            self.finder.remember(frame, box, add=add)
        with self._lock:
            self._tracker, self._low = tracker, 0
            if appearance is not None:
                self._look = appearance
            self.track = Track(label, box, 1.0, False)

    def reseed(self, frame: np.ndarray, box: Box) -> None:
        """Start again from a box found anew (Claude found the lost part); its look is kept too,
        since the part may look different now."""
        self._seed(frame, box, self.track.label if self.track else "", add=True)

    def _search(self, frame: np.ndarray, track: Track) -> None:
        """Lost: look for the part on the whole frame; start tracking again where it matches."""
        if self._look is None:
            return
        if self.finder is not None and self.finder.ready:
            hit = self.finder.find(frame)
            self.gpu_searches += 1
            if hit:
                box, _, over = hit
                color = self._look.color(frame, box)
                if over > self.best_gpu[0]:
                    self.best_gpu = (over, color)
                if over >= self.gpu_margin and color >= self.gpu_color:
                    self._found(frame, box, track, f"GPU 일치 +{over:.2f}, 색 {color:.2f}")
                    return
        now = time.monotonic()
        if now - self._searched < self.search_s:
            return
        self._searched = now
        c = time.thread_time()
        hit = self._look.find(frame)
        self.search_cpu_s += time.thread_time() - c
        self.searches += 1
        if hit and hit[1] > self.best_match:
            self.best_match, self.best_color = hit[1], hit[2]
        if not hit or hit[1] < self.match_score or hit[2] < self.color_score:
            return
        self._found(frame, hit[0], track, f"모양 일치 {hit[1]:.2f}, 색 {hit[2]:.2f}")

    def _found(self, frame: np.ndarray, box: Box, track: Track, why: str) -> None:
        with self._lock:
            if self.track is not track:  # reseeded or stopped meanwhile
                return
        self._seed(frame, box, track.label, look=False)  # keep the look it was found by
        if self.on_found:
            self.on_found(self.track, why)

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        self._thread = None
        self.track = None

    def _loop(self) -> None:
        cv2.setNumThreads(1)
        period = 1.0 / self.fps
        _, fid = self.camera.latest()
        while not self._stop.is_set():
            t0 = time.monotonic()
            frame, fid = self.camera.wait_frame(fid, timeout=0.5)
            if frame is None or self._stop.is_set():
                continue
            with self._lock:
                tracker, track = self._tracker, self.track
            if track is None:
                self._stop.wait(0.1)
                continue
            if track.lost:  # search locally until found here or reseeded from outside
                self._search(frame, track)
                continue
            c = time.thread_time()
            box, score = tracker.update(frame)
            self.cpu_s += time.thread_time() - c
            self.updates += 1
            with self._lock:
                if tracker is not self._tracker:  # reseeded meanwhile
                    continue
                self._low = self._low + 1 if (box is None or score < self.lost_score) else 0
                lost = self._low >= self.lost_frames
                if lost:
                    self.best_match, self.best_color = 0.0, -1.0
                    self.best_gpu = (-1.0, -1.0)
                self.track = Track(track.label, box if (box and not lost) else track.box, score, lost)
                now = self.track
            if self.on_update:
                self.on_update(now)
            if lost and self.on_lost:
                self.on_lost(now)
            self._stop.wait(max(0.0, period - (time.monotonic() - t0)))
