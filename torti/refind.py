"""Find a lost part again on the GPU (FR-89a), in the .venv-tts worker (``torti.refind_worker``).

Template matching (``track.Appearance``) misses a part that came back turned or held in a hand, and
Claude takes 2 s of waiting plus ~1 s; OWLv2 one-shot detection finds it turned 30-170 degrees or
scaled 0.8-1.2x (synthetic desk photos, 15/15) in ~87 ms. The worker starts on the first tracking
command and stays up (~0.9 GB GPU); until it is ready the follower uses template matching only.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading

import cv2
import numpy as np

from . import ROOT

WORKER_PYTHON = ROOT / ".venv-tts" / "Scripts" / "python.exe"
WORK = 960  # long side of the frame sent (the model looks at 960x960)


def available() -> bool:
    return WORKER_PYTHON.exists()


class GpuFinder:
    """Client of one worker process. Thread-safe; ``remember``/``find`` block ~0.1 s each."""

    def __init__(self, on_ready=None) -> None:
        self.error: str | None = None
        self.load_s: float | None = None
        self.on_ready = on_ready  # called with (finder) once the model is loaded, or failed
        self._lock = threading.Lock()  # one request at a time
        self._ready = threading.Event()
        self._pending: list[tuple[np.ndarray, list[float], bool]] = []  # remembered before ready
        self._proc: subprocess.Popen | None = None

    @property
    def ready(self) -> bool:
        return self._ready.is_set() and not self.error

    def start(self) -> None:
        """Start the worker (if not yet); returns at once, the model loads in ~5-25 s."""
        if self._proc is not None:
            return
        env = dict(os.environ, PYTHONIOENCODING="utf-8", HF_HUB_DISABLE_PROGRESS_BARS="1",
                   TRANSFORMERS_VERBOSITY="error")
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self._proc = subprocess.Popen(
            [str(WORKER_PYTHON), "-m", "torti.refind_worker"], cwd=str(ROOT), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=flags)
        threading.Thread(target=self._wait_ready, daemon=True, name="refind-load").start()

    def _wait_ready(self) -> None:
        msg = self._reply()
        if msg is None or "error" in msg:
            self.error = (msg or {}).get("error", "GPU 다시 찾기 프로세스가 종료됨")
        else:
            self.load_s = msg.get("load_s")
            with self._lock:
                self._ready.set()
                pending, self._pending = self._pending, []
                for small, box, add in pending:
                    self._ask("remember", small, box=box, add=add)
        if self.on_ready:
            self.on_ready(self)

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            self._proc.stdin.close()
            self._proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            self._proc.kill()

    @staticmethod
    def _small(frame: np.ndarray) -> np.ndarray:
        k = WORK / max(frame.shape[:2])
        if k >= 1:
            return np.ascontiguousarray(frame)
        return cv2.resize(frame, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)  # ~2 ms from 1080p

    def _reply(self) -> dict | None:
        line = self._proc.stdout.readline()
        if not line:
            return None
        try:
            return json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return None

    def _ask(self, op: str, small: np.ndarray, **extra) -> dict | None:
        """One request and its reply; caller holds the lock."""
        h, w = small.shape[:2]
        head = dict(op=op, w=w, h=h, n=small.nbytes, **extra)
        try:
            self._proc.stdin.write((json.dumps(head) + "\n").encode() + small.tobytes())
            self._proc.stdin.flush()
        except OSError:
            self.error = "GPU 다시 찾기에 보낼 수 없음"
            return None
        msg = self._reply()
        if msg is None:
            self.error = "GPU 다시 찾기 프로세스가 종료됨"
        return msg

    def remember(self, frame: np.ndarray, box, add: bool = False) -> None:
        """The part's look on ``frame`` at ``box`` (fractions); ``add`` keeps the earlier looks too
        (a part found again by Claude may look different now)."""
        if self.error:
            return
        small = self._small(frame)
        with self._lock:
            if not self._ready.is_set():
                self._pending = (self._pending if add else []) + [(small, list(box), add)]
                return
            self._ask("remember", small, box=list(box), add=add)

    def find(self, frame: np.ndarray) -> tuple[tuple[float, float, float, float], float, float] | None:
        """Best box on ``frame``: (box, cosine, margin over a wrong answer's level), or None."""
        if not self.ready:
            return None
        small = self._small(frame)
        with self._lock:
            msg = self._ask("find", small)
        if not msg or not msg.get("box"):
            return None
        return tuple(msg["box"]), float(msg["cos"]), float(msg["over"])
