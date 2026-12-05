"""Can a GPU one-shot detector find a lost part again faster than template matching + Claude?

Runs in .venv-tts (torch + transformers there):
    .venv-tts\\Scripts\\python spike\\refind_gpu.py [--model google/owlv2-base-patch16-ensemble] [image]

OWL-ViT/OWLv2 image-guided detection: the part's box on the frame where Claude found it picks one of
the model's box embeddings as the query; on a later frame every predicted box is scored against it.
Synthetic test: a part is cut out, turned (0-90 deg), scaled and pasted elsewhere, its old place
covered with the desk color. Prints ms per frame and whether the best box lands on the pasted part.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import torti  # noqa: F401,E402 - HF_HOME into the project cache

import numpy as np  # noqa: E402
import torch  # noqa: E402
import torch.nn.functional as F  # noqa: E402
from PIL import Image  # noqa: E402
from transformers import Owlv2ForObjectDetection, OwlViTForObjectDetection  # noqa: E402


class OneShot:
    def __init__(self, name: str, half: bool = True) -> None:
        cls = Owlv2ForObjectDetection if "owlv2" in name else OwlViTForObjectDetection
        self.model = cls.from_pretrained(name).cuda().eval()
        self.dtype = torch.float16 if half else torch.float32
        self.model.to(self.dtype)
        self.size = self.model.config.vision_config.image_size
        self.v2 = "owlv2" in name
        cfg = self.model.config.vision_config
        self.mean = torch.tensor([0.48145466, 0.4578275, 0.40821073], device="cuda").view(1, 3, 1, 1)
        self.std = torch.tensor([0.26862954, 0.26130258, 0.27577711], device="cuda").view(1, 3, 1, 1)
        self.query: torch.Tensor | None = None
        _ = cfg

    def _prep(self, bgr: np.ndarray) -> tuple[torch.Tensor, int]:
        """Pad to a square (bottom/right, gray), resize to the model's size. Returns tensor, side."""
        h, w = bgr.shape[:2]
        side = max(h, w)
        t = torch.from_numpy(bgr).cuda().permute(2, 0, 1)[None].flip(1).float() / 255  # RGB
        sq = torch.full((1, 3, side, side), 0.5, device="cuda")
        sq[:, :, :h, :w] = t
        sq = F.interpolate(sq, size=(self.size, self.size), mode="area")
        return ((sq - self.mean) / self.std).to(self.dtype), side

    @torch.no_grad()
    def _run(self, bgr: np.ndarray):
        t, side = self._prep(bgr)
        m = self.model
        fmap = m.image_embedder(pixel_values=t)[0]
        b, gh, gw, d = fmap.shape
        feats = fmap.reshape(b, gh * gw, d)
        boxes = m.box_predictor(feats, fmap)[0]  # cx, cy, w, h in the padded square, 0..1
        _, embeds = m.class_predictor(feats)
        return feats, boxes, F.normalize(embeds[0].float(), dim=-1), side  # (returned unnormalized)

    def _to_frac(self, boxes: torch.Tensor, side: int, w: int, h: int) -> torch.Tensor:
        cx, cy, bw, bh = boxes.unbind(-1)
        x1, y1, x2, y2 = cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2
        return torch.stack([x1 * side / w, y1 * side / h, x2 * side / w, y2 * side / h], -1)

    def remember(self, bgr: np.ndarray, box) -> float:
        """Pick the query embedding: the predicted box best overlapping ``box`` (fractions)."""
        h, w = bgr.shape[:2]
        _, boxes, embeds, side = self._run(bgr)
        fr = self._to_frac(boxes.float(), side, w, h)
        tb = torch.tensor(box, device="cuda")
        iou = _iou(fr, tb)
        i = int(iou.argmax())
        self.query = embeds[i]
        return float(iou[i])

    @torch.no_grad()
    def find(self, bgr: np.ndarray):
        h, w = bgr.shape[:2]
        _, boxes, embeds, side = self._run(bgr)
        score = (embeds.float() @ self.query.float())  # cosine: both are unit vectors
        i = int(score.argmax())
        fr = self._to_frac(boxes.float(), side, w, h)
        far = _iou(fr, fr[i]) < 0.1  # best score of a box elsewhere: how close a wrong answer gets
        j = int(torch.where(far, score, torch.full_like(score, -9)).argmax())
        self.other_box = [float(v) for v in fr[j]]
        return [float(v) for v in fr[i]], float(score[i]), float(score[j])


def _iou(a: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    x1 = torch.maximum(a[:, 0], b[0]); y1 = torch.maximum(a[:, 1], b[1])
    x2 = torch.minimum(a[:, 2], b[2]); y2 = torch.minimum(a[:, 3], b[3])
    inter = (x2 - x1).clamp(min=0) * (y2 - y1).clamp(min=0)
    area = (a[:, 2] - a[:, 0]) * (a[:, 3] - a[:, 1]) + (b[2] - b[0]) * (b[3] - b[1])
    return inter / (area - inter + 1e-9)


def iou1(a, b) -> float:
    return float(_iou(torch.tensor([a]), torch.tensor(b))[0])


def hist(bgr: np.ndarray, box) -> np.ndarray:
    """Hue-saturation histogram 18x8 like torti.track.Appearance (PIL HSV, hue 0-255)."""
    H, W = bgr.shape[:2]
    x1, y1, x2, y2 = [int(round(v)) for v in (box[0] * W, box[1] * H, box[2] * W, box[3] * H)]
    crop = bgr[max(0, y1):max(y1 + 1, y2), max(0, x1):max(x1 + 1, x2), ::-1]
    hsv = np.asarray(Image.fromarray(np.ascontiguousarray(crop)).convert("HSV")).reshape(-1, 3)
    h, _, _ = np.histogram2d(hsv[:, 0], hsv[:, 1], bins=[18, 8], range=[[0, 256], [0, 256]])
    return h.ravel() / max(h.sum(), 1)


def correl(a: np.ndarray, b: np.ndarray) -> float:
    a, b = a - a.mean(), b - b.mean()
    return float((a * b).sum() / (np.sqrt((a * a).sum() * (b * b).sum()) + 1e-12))


def inside(a, b) -> bool:
    cx, cy = (a[0] + a[2]) / 2, (a[1] + a[3]) / 2
    return b[0] <= cx <= b[2] and b[1] <= cy <= b[3]


def moved(img: np.ndarray, box_px, angle: float, scale: float, to_xy) -> tuple[np.ndarray, list[float]]:
    """Cut the part out, cover its place with the desk color, paste it turned/scaled at ``to_xy``."""
    x1, y1, x2, y2 = box_px
    part = img[y1:y2, x1:x2].copy()
    out = img.copy()
    desk = np.median(img[max(0, y1 - 40):y1, x1:x2].reshape(-1, 3), axis=0) if y1 > 40 else \
        np.median(img[y2:y2 + 40, x1:x2].reshape(-1, 3), axis=0)
    out[y1:y2, x1:x2] = desk.astype(np.uint8)
    ph, pw = part.shape[:2]
    size = (max(1, int(pw * scale)), max(1, int(ph * scale)))
    rot = np.asarray(Image.fromarray(part).resize(size).rotate(angle, expand=True))
    mask = np.asarray(Image.fromarray(np.full((size[1], size[0]), 255, np.uint8)).rotate(angle, expand=True))
    nh, nw = rot.shape[:2]
    x, y = to_xy
    nh, nw = min(nh, out.shape[0] - y), min(nw, out.shape[1] - x)
    region = out[y:y + nh, x:x + nw]
    region[mask[:nh, :nw] > 0] = rot[:nh, :nw][mask[:nh, :nw] > 0]
    H, W = img.shape[:2]
    return out, [x / W, y / H, (x + nw) / W, (y + nh) / H]


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="google/owlv2-base-patch16-ensemble")
    ap.add_argument("--fp32", action="store_true")
    ap.add_argument("image", nargs="?", default=str(ROOT / "data/bench/probe_dshow_raw.jpg"))
    a = ap.parse_args()
    img = np.asarray(Image.open(a.image).convert("RGB"))[:, :, ::-1].copy()  # BGR like a camera frame
    H, W = img.shape[:2]
    t0 = time.perf_counter()
    det = OneShot(a.model, half=not a.fp32)
    print(f"load {time.perf_counter() - t0:.1f}s, input {det.size}px, "
          f"GPU mem {torch.cuda.max_memory_allocated() / 2**20:.0f} MB")
    parts = {"wipe": (1010, 900, 1300, 1080), "mouse": (345, 265, 545, 440), "lens box": (0, 575, 215, 770)}
    for name, px in parts.items():
        box = [px[0] / W, px[1] / H, px[2] / W, px[3] / H]
        got = det.remember(img, box)
        ref = hist(img, box)
        print(f"\n{name}: query box overlap {got:.2f}")
        for angle, scale, to in [(0, 1.0, (700, 120)), (30, 1.0, (700, 120)), (90, 1.0, (1450, 450)),
                                 (45, 0.8, (150, 820)), (170, 1.2, (900, 60))]:
            frame, truth = moved(img, px, angle, scale, to)
            got_box, s, s2 = det.find(frame)
            print(f"  turn {angle:3d} scale {scale:.1f}: cos {s:.2f} (elsewhere {s2:.2f}) "
                  f"{'HIT ' if inside(got_box, truth) else 'MISS'} overlap {iou1(got_box, truth):.2f} "
                  f"color {correl(ref, hist(frame, got_box)):.2f} (elsewhere {correl(ref, hist(frame, det.other_box)):.2f})")
        gone, _ = moved(img, px, 0, 0.01, (0, 0))
        gb, s, _ = det.find(gone)
        print(f"  gone: best cos {s:.2f} color {correl(ref, hist(gone, gb)):.2f}")
    torch.cuda.synchronize()
    for _ in range(3):
        det.find(img)
    torch.cuda.synchronize()
    n, t0 = 20, time.perf_counter()
    for _ in range(n):
        det.find(img)
    torch.cuda.synchronize()
    print(f"\nfind: {(time.perf_counter() - t0) / n * 1000:.1f} ms/frame (1080p in, incl. resize), "
          f"GPU mem peak {torch.cuda.max_memory_allocated() / 2**20:.0f} MB")


if __name__ == "__main__":
    main()
