r"""Object tracking check (FR-89a): record the desk, let Claude find a target on the first frame,
then run each tracker over the same frames and compare CPU time, score and where the box went.

    .venv\Scripts\python spike\track_test.py record --seconds 20 --delay 5     # records data\track\clip
    .venv\Scripts\python spike\track_test.py run "보드의 IC"                     # Claude finds it, trackers follow
    .venv\Scripts\python spike\track_test.py run --box 0.4,0.4,0.5,0.5          # or a box by hand

Torti must be closed (it holds the camera). While recording: hold the target still, move it slowly,
cover it with a hand for a second, uncover it. Annotated videos go to data\track\.
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from torti import ROOT  # noqa: E402
from torti.camera import Camera, read_image  # noqa: E402
from torti.track import BoxTracker  # noqa: E402

OUT = ROOT / "data" / "track"
CLIP = OUT / "clip"


def record(seconds: float, delay: float, fps: float) -> None:
    cv2.setNumThreads(1)
    cam = Camera()
    if not cam.open():
        sys.exit(f"카메라 없음: {cam.problem}")
    print(f"카메라: {cam.name} {cam.format}")
    CLIP.mkdir(parents=True, exist_ok=True)
    for f in CLIP.glob("*.jpg"):
        f.unlink()
    for i in range(int(delay), 0, -1):
        print(f"{i}...", flush=True)
        time.sleep(1)
    print("녹화 시작", flush=True)
    t0, n, fid = time.monotonic(), 0, 0
    while time.monotonic() - t0 < seconds:
        frame, fid = cam.wait_frame(fid, timeout=0.5)
        if frame is None:
            continue
        cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tofile(str(CLIP / f"{n:05d}.jpg"))
        n += 1
        time.sleep(max(0.0, t0 + n / fps - time.monotonic()))
    cam.close()
    print(f"녹화 끝: {n}장, {n / seconds:.1f}fps -> {CLIP}")


def find(frame: np.ndarray, target: str) -> tuple[tuple[float, float, float, float], str]:
    from torti.closeup import Inspector
    from torti.config import Settings
    from torti.paths import workspace_dir
    from torti.visual import Pointer

    s = Settings()
    inspector = Inspector(Pointer(s.inspect_model, cwd=workspace_dir()), s.long_edge)
    box, secs, label = inspector.find(frame, f"{target} 위치")
    inspector.pointer.stop()
    if not box:
        sys.exit(f"Claude가 '{target}'을 찾지 못함 ({secs:.1f}s)")
    print(f"Claude: '{label}' {tuple(round(v, 3) for v in box)} ({secs:.1f}s)")
    return box, label


def draw(frame: np.ndarray, box, score: float, label: str, lost: bool) -> np.ndarray:
    h, w = frame.shape[:2]
    img = cv2.resize(frame, (960, round(960 * h / w)), interpolation=cv2.INTER_AREA)
    if box:
        x1, y1, x2, y2 = (round(box[0] * 960), round(box[1] * img.shape[0]),
                          round(box[2] * 960), round(box[3] * img.shape[0]))
        color = (0, 0, 255) if lost else (0, 220, 0)
        cv2.rectangle(img, (x1, y1), (x2, y2), color, 2)
        cv2.putText(img, f"{label} {score:.2f}", (x1, max(y1 - 6, 14)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1)
    return img


def run(target: str | None, box_arg: str | None, kinds: list[str], scales: list[float], lost_score: float) -> None:
    cv2.setNumThreads(1)
    files = sorted(CLIP.glob("*.jpg"))
    if not files:
        sys.exit("녹화 먼저: track_test.py record")
    frames = [read_image(f) for f in files]
    print(f"프레임 {len(frames)}장 {frames[0].shape[1]}x{frames[0].shape[0]}")
    if box_arg:
        box, label = tuple(float(v) for v in box_arg.split(",")), "box"
    else:
        box, label = find(frames[0], target)
    print(f"{'추적기':<10}{'배율':>5}{'ms 중앙':>9}{'95%':>7}{'최대':>7}{'점수 중앙':>10}{'최저':>7}{'낮음(<' + str(lost_score) + ')':>11}")
    for kind in kinds:
        for scale in scales:
            tr = BoxTracker(kind, scale)
            c = time.thread_time()
            tr.init(frames[0], box)
            init_ms = (time.thread_time() - c) * 1000
            cpu, scores, low = [], [], 0  # per-update wall ms: thread_time ticks are 15.6 ms on Windows; one thread, so wall ~ CPU
            vw = cv2.VideoWriter(str(OUT / f"{kind}_{scale:g}.mp4"), cv2.VideoWriter_fourcc(*"mp4v"), 20,
                                 (960, round(960 * frames[0].shape[0] / frames[0].shape[1])))
            vw.write(draw(frames[0], box, 1.0, label, False))
            for f in frames[1:]:
                c = time.perf_counter()
                b, score = tr.update(f)
                cpu.append((time.perf_counter() - c) * 1000)
                scores.append(score)
                low += score < lost_score
                vw.write(draw(f, b, score, label, b is None or score < lost_score))
            vw.release()
            cpu.sort()
            print(f"{kind:<10}{scale:>5g}{statistics.median(cpu):>9.1f}{cpu[int(len(cpu) * 0.95)]:>7.1f}{cpu[-1]:>7.1f}"
                  f"{statistics.median(scores):>10.2f}{min(scores):>7.2f}{low:>7}/{len(scores)}   (init {init_ms:.0f}ms)")
    print(f"영상: {OUT}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--seconds", type=float, default=20)
    r.add_argument("--delay", type=float, default=5)
    r.add_argument("--fps", type=float, default=20)
    u = sub.add_parser("run")
    u.add_argument("target", nargs="?")
    u.add_argument("--box")
    u.add_argument("--kinds", default="nano,vit")
    u.add_argument("--scales", default="1")
    u.add_argument("--lost", type=float, default=0.3)
    a = ap.parse_args()
    if a.cmd == "record":
        record(a.seconds, a.delay, a.fps)
    else:
        if not a.target and not a.box:
            ap.error("target 또는 --box")
        run(a.target, a.box, a.kinds.split(","), [float(s) for s in a.scales.split(",")], a.lost)


if __name__ == "__main__":
    main()
