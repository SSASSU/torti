"""GPU re-find worker (runs in .venv-tts, which has torch + CUDA; see ``torti.refind``).

OWLv2 image-guided one-shot detection: on the frame where the part was found, the model's box that
best overlaps the part's box gives a query embedding; on a later frame every box the model predicts
is compared with it (cosine). ~87 ms per frame on an RTX 4070 SUPER (fp16, 960 px), ~0.9 GB.

Protocol on stdin/stdout, one JSON line each way, a request followed by ``n`` bytes of a BGR frame
(the client shrinks it to a 960-px long side first):
    {"op": "remember", "w": .., "h": .., "n": .., "box": [x1, y1, x2, y2], "add": false}
        -> {"ok": true, "iou": .., "level": ..}
    {"op": "find", "w": .., "h": .., "n": ..} -> {"box": [..] | null, "cos": .., "over": ..}
Boxes are fractions of the frame. ``level`` is the best match elsewhere on the reference frame (how
close a wrong answer gets); ``over`` is the best box's cosine minus its query's level.
"""

from __future__ import annotations

import json
import sys
import time

import torti  # noqa: F401 - HF_HOME into the project cache before transformers loads

import numpy as np
import torch
import torch.nn.functional as F

MODEL = "google/owlv2-base-patch16-ensemble"
MAX_QUERIES = 4  # the look it was first found by, then up to three found again by Claude
MEAN = (0.48145466, 0.4578275, 0.40821073)
STD = (0.26862954, 0.26130258, 0.27577711)


def iou(a: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    x1 = torch.maximum(a[:, 0], b[0])
    y1 = torch.maximum(a[:, 1], b[1])
    x2 = torch.minimum(a[:, 2], b[2])
    y2 = torch.minimum(a[:, 3], b[3])
    inter = (x2 - x1).clamp(min=0) * (y2 - y1).clamp(min=0)
    area = (a[:, 2] - a[:, 0]) * (a[:, 3] - a[:, 1]) + (b[2] - b[0]) * (b[3] - b[1])
    return inter / (area - inter + 1e-9)


class OneShot:
    def __init__(self) -> None:
        from transformers import Owlv2ForObjectDetection
        self.model = Owlv2ForObjectDetection.from_pretrained(MODEL).cuda().eval().half()
        self.size = self.model.config.vision_config.image_size
        self.mean = torch.tensor(MEAN, device="cuda").view(1, 3, 1, 1)
        self.std = torch.tensor(STD, device="cuda").view(1, 3, 1, 1)
        self.queries: list[tuple[torch.Tensor, float]] = []  # (unit embedding, level)

    @torch.no_grad()
    def _run(self, bgr: np.ndarray) -> tuple[torch.Tensor, torch.Tensor]:
        """All predicted boxes (fractions of the frame) and their unit class embeddings."""
        h, w = bgr.shape[:2]
        side = max(h, w)
        t = torch.from_numpy(bgr).cuda().permute(2, 0, 1)[None].flip(1).float() / 255  # RGB
        sq = torch.full((1, 3, side, side), 0.5, device="cuda")  # OWLv2 pads bottom/right with gray
        sq[:, :, :h, :w] = t
        if side != self.size:
            sq = F.interpolate(sq, size=(self.size, self.size), mode="area")
        x = ((sq - self.mean) / self.std).half()
        m = self.model
        fmap = m.image_embedder(pixel_values=x)[0]
        b, gh, gw, d = fmap.shape
        feats = fmap.reshape(b, gh * gw, d)
        cx, cy, bw, bh = m.box_predictor(feats, fmap)[0].float().unbind(-1)
        k = torch.tensor([side / w, side / h, side / w, side / h], device="cuda")
        boxes = torch.stack([cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2], -1) * k
        _, embeds = m.class_predictor(feats)
        return boxes, F.normalize(embeds[0].float(), dim=-1)  # returned unnormalized

    def remember(self, bgr: np.ndarray, box: list[float], add: bool) -> dict:
        boxes, embeds = self._run(bgr)
        overlap = iou(boxes, torch.tensor(box, device="cuda"))
        i = int(overlap.argmax())
        q = embeds[i]
        cos = embeds @ q
        far = iou(boxes, boxes[i]) < 0.1
        level = float(cos[far].max()) if far.any() else 0.0
        if add and self.queries:  # keep the first look, then the newest ones
            self.queries = self.queries[:1] + (self.queries[1:] + [(q, level)])[-(MAX_QUERIES - 1):]
        else:
            self.queries = [(q, level)]
        return {"ok": True, "iou": round(float(overlap[i]), 3), "level": round(level, 3)}

    def find(self, bgr: np.ndarray) -> dict:
        if not self.queries:
            return {"box": None}
        boxes, embeds = self._run(bgr)
        best = None
        for q, level in self.queries:
            cos = embeds @ q
            i = int(cos.argmax())
            over = float(cos[i]) - level
            if best is None or over > best[2]:
                best = (i, float(cos[i]), over)
        i, cos, over = best
        return {"box": [round(float(v), 4) for v in boxes[i]], "cos": round(cos, 3), "over": round(over, 3)}


def main() -> None:
    out = sys.stdout
    inp = sys.stdin.buffer

    def send(obj: dict) -> None:
        out.write(json.dumps(obj) + "\n")
        out.flush()

    t0 = time.perf_counter()
    try:
        det = OneShot()
        det.find(np.zeros((540, 960, 3), np.uint8))  # warm up (cuDNN picks its kernels)
    except Exception as e:  # noqa: BLE001 - report any load failure to the client
        send({"error": f"{type(e).__name__}: {e}"})
        return
    send({"ready": True, "load_s": round(time.perf_counter() - t0, 1)})
    while True:
        line = inp.readline()
        if not line:
            return
        req = json.loads(line)
        data = inp.read(req["n"])
        if len(data) < req["n"]:
            return
        frame = np.frombuffer(data, np.uint8).reshape(req["h"], req["w"], 3)
        try:
            if req["op"] == "remember":
                send(det.remember(frame, req["box"], bool(req.get("add"))))
            else:
                t = time.perf_counter()
                r = det.find(frame)
                r["ms"] = round((time.perf_counter() - t) * 1000, 1)
                send(r)
        except Exception as e:  # noqa: BLE001
            send({"error": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    main()
