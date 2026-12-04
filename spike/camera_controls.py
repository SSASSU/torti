"""What the camera offers, read-only: DirectShow formats (compressed or not, sizes, frame rates)
and the standard UVC image controls (range, default, current value, auto/manual).
Nothing is changed on the device.

    .venv\\Scripts\\python spike\\camera_controls.py [name-substring] [--stream [--save=DIR]]

--stream also opens the camera with OpenCV in several request orders (one of them exactly the old
torti/camera.py order) and reports the format the driver actually delivers, the frame rate, and
still-scene sharpness/noise/JPEG-blockiness. --save=DIR writes a centre crop per request.
"""

from __future__ import annotations

import sys
import time
from ctypes import HRESULT, POINTER, c_long

from comtypes import COMMETHOD, GUID, IUnknown
from pygrabber.dshow_core import IAMStreamConfig
from pygrabber.dshow_graph import FilterGraph

_RANGE_GET_SET = [
    COMMETHOD([], HRESULT, "GetRange", (["in"], c_long, "Property"), (["out"], POINTER(c_long), "pMin"),
              (["out"], POINTER(c_long), "pMax"), (["out"], POINTER(c_long), "pSteppingDelta"),
              (["out"], POINTER(c_long), "pDefault"), (["out"], POINTER(c_long), "pCapsFlags")),
    COMMETHOD([], HRESULT, "Set", (["in"], c_long, "Property"), (["in"], c_long, "lValue"),
              (["in"], c_long, "Flags")),
    COMMETHOD([], HRESULT, "Get", (["in"], c_long, "Property"), (["out"], POINTER(c_long), "lValue"),
              (["out"], POINTER(c_long), "Flags")),
]


class IAMVideoProcAmp(IUnknown):
    _iid_ = GUID("{C6E13360-30AC-11d0-A18C-00A0C9118956}")
    _methods_ = _RANGE_GET_SET


class IAMCameraControl(IUnknown):
    _iid_ = GUID("{C6E13370-30AC-11d0-A18C-00A0C9118956}")
    _methods_ = _RANGE_GET_SET


# KSPROPERTY_VIDEOPROCAMP_* / KSPROPERTY_CAMERACONTROL_* ids (ksmedia.h). Ids past the classic
# DirectShow enums are tried too; drivers that don't route them just fail the call.
PROCAMP = {0: "brightness", 1: "contrast", 2: "hue", 3: "saturation", 4: "sharpness", 5: "gamma",
           6: "color_enable", 7: "white_balance(K)", 8: "backlight_comp", 9: "gain",
           10: "digital_multiplier", 12: "white_balance_component", 13: "powerline(0off 1=50 2=60 3auto)"}
CAMCTRL = {0: "pan", 1: "tilt", 2: "roll", 3: "zoom", 4: "exposure(log2 s)", 5: "iris", 6: "focus",
           8: "privacy", 19: "auto_exposure_priority"}
FOURCC_GUID_TAIL = "-0000-0010-8000-00AA00389B71}"
NAMED_SUBTYPES = {"{E436EB7D-524F-11CE-9F53-0020AF0BA770}": "RGB24", "{E436EB7E-524F-11CE-9F53-0020AF0BA770}": "RGB32"}


def subtype_name(guid: GUID) -> str:
    s = str(guid).upper()
    if s.endswith(FOURCC_GUID_TAIL):
        code = int(s[1:9], 16)
        return "".join(chr((code >> 8 * i) & 0xFF) for i in range(4))
    return NAMED_SUBTYPES.get(s, s)


def flags_text(flags: int) -> str:
    return "/".join(n for bit, n in ((1, "auto"), (2, "manual")) if flags & bit) or str(flags)


def exposure_text(v: int) -> str:
    return f"1/{2 ** -v:g}s" if v < 0 else f"{2 ** v:g}s"


def formats(vi) -> None:
    sc = vi.get_out().QueryInterface(IAMStreamConfig)
    count, _ = sc.GetNumberOfCapabilities()
    seen = set()
    print("\n== Formats (DirectShow output pin) ==")
    for i in range(count):
        mt, caps = sc.GetStreamCaps(i)
        name = subtype_name(mt.contents.subtype)
        w, h = caps.MaxOutputSize.cx, caps.MaxOutputSize.cy
        fast = 1e7 / caps.MinFrameInterval if caps.MinFrameInterval else 0
        slow = 1e7 / caps.MaxFrameInterval if caps.MaxFrameInterval else 0
        key = (name, w, h, round(fast, 2), round(slow, 2))
        if key in seen:
            continue
        seen.add(key)
        compressed = "compressed" if mt.contents.bTemporalCompression or name in ("MJPG", "H264", "HEVC") else "uncompressed"
        print(f"  #{i:<2} {name:5} {w}x{h:<5} {slow:5.1f}-{fast:5.1f} fps  {compressed}")


def controls(instance, iface, table: dict[int, str], title: str) -> None:
    print(f"\n== {title} ==")
    try:
        ctl = instance.QueryInterface(iface)
    except Exception as e:  # noqa: BLE001
        print(f"  (not available: {e})")
        return
    for pid, name in table.items():
        try:
            lo, hi, step, default, caps = ctl.GetRange(pid)
        except Exception:  # noqa: BLE001 - property not supported by this device/driver
            continue
        try:
            value, flags = ctl.Get(pid)
            now = f"{value:>6} ({flags_text(flags)})"
        except Exception as e:  # noqa: BLE001
            now = f"? ({e.__class__.__name__})"
        extra = ""
        if pid == 4 and table is CAMCTRL:
            extra = f"  = {exposure_text(value)}, range {exposure_text(lo)}..{exposure_text(hi)}" if "?" not in now else ""
        print(f"  {name:32} now {now:18} default {default:>6}  range {lo}..{hi} step {step}  modes {flags_text(caps)}{extra}")


def _quality(frames) -> dict:
    """Still-scene numbers. sharp: mean |Laplacian| (fine detail). noise: frame-to-frame change.
    block: edge strength on the 8-pixel JPEG grid vs elsewhere (about 1.00 = no JPEG blocks)."""
    import cv2
    import numpy as np

    g = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32) for f in frames[-8:]]
    sharp = float(np.mean(np.abs(cv2.Laplacian(g[-1], cv2.CV_32F))))
    noise = float(np.median([np.std(a - b) / np.sqrt(2) for a, b in zip(g, g[1:])]))
    dx = np.abs(np.diff(g[-1], axis=1))
    on_grid = (np.arange(dx.shape[1]) % 8) == 7  # between pixel 8k+7 and 8k+8
    block = float(dx[:, on_grid].mean() / dx[:, ~on_grid].mean())
    return {"sharp": sharp, "noise": noise, "block": block, "mean": float(g[-1].mean())}


# Request orders: "torti" is exactly what torti/camera.py did (FOURCC set before the size).
CONFIGS = {
    "torti(MJPG first)": [("FOURCC", "MJPG"), ("W", 1920), ("H", 1080), ("BUF", 1)],
    "size, then MJPG": [("W", 1920), ("H", 1080), ("FOURCC", "MJPG")],
    "size, then YUY2": [("W", 1920), ("H", 1080), ("FOURCC", "YUY2")],
    "size, then NV12": [("W", 1920), ("H", 1080), ("FOURCC", "NV12")],
    "size, YUY2, 60fps": [("W", 1920), ("H", 1080), ("FOURCC", "YUY2"), ("FPS", 60)],
}


def stream(index: int, seconds: float = 2.5, save: str | None = None) -> None:
    import cv2

    props = {"W": cv2.CAP_PROP_FRAME_WIDTH, "H": cv2.CAP_PROP_FRAME_HEIGHT, "FPS": cv2.CAP_PROP_FPS,
             "BUF": cv2.CAP_PROP_BUFFERSIZE, "FOURCC": cv2.CAP_PROP_FOURCC}
    print("\n== OpenCV DirectShow: what each request order actually delivers (keep the scene still) ==")
    for label, steps in CONFIGS.items():
        cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
        if not cap.isOpened():
            print(f"  {label:20} open failed (another app may hold the camera)")
            continue
        for key, val in steps:
            cap.set(props[key], cv2.VideoWriter_fourcc(*val) if key == "FOURCC" else val)
        frames, n, t0, n0 = [], 0, None, 0
        end = time.monotonic() + seconds + 1.0
        while time.monotonic() < end:
            ok, f = cap.read()
            if not ok:
                continue
            n += 1
            if n == 15:  # skip start-up frames (exposure settling) when timing
                t0, n0 = time.monotonic(), n
            if t0:
                frames = (frames + [f])[-8:]
        fps = (n - n0) / (time.monotonic() - t0) if t0 else 0
        code = int(cap.get(cv2.CAP_PROP_FOURCC))
        got = "".join(chr((code >> 8 * i) & 0xFF) for i in range(4))
        cap.release()
        if not frames:
            print(f"  {label:20} no frames")
            continue
        q = _quality(frames)
        h, w = frames[-1].shape[:2]
        print(f"  {label:20} -> {got!r} {w}x{h} {fps:5.1f} fps | sharp {q['sharp']:.2f}  noise {q['noise']:.2f}  "
              f"block {q['block']:.3f}  mean {q['mean']:.0f}")
        if save:
            import os

            name = label.split("(")[0].replace(", ", "_").replace(" ", "_")
            cy, cx = h // 2, w // 2
            cv2.imwrite(os.path.join(save, f"{name}.png"), frames[-1][cy - 200:cy + 200, cx - 300:cx + 300])


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # device names may not fit the console codepage
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    want = args[0] if args else "facecam"
    graph = FilterGraph()
    names = graph.get_input_devices()
    print("DirectShow video inputs:", names)
    index = next((i for i, n in enumerate(names) if want.lower() in n.lower()), None)
    if index is None:
        sys.exit(f"no camera matching {want!r}")
    print(f"Using #{index}: {names[index]}")
    graph.add_video_input_device(index)
    vi = graph.get_input_device()
    formats(vi)
    controls(vi.instance, IAMVideoProcAmp, PROCAMP, "Image controls (IAMVideoProcAmp)")
    controls(vi.instance, IAMCameraControl, CAMCTRL, "Camera controls (IAMCameraControl)")
    graph.remove_filters()
    if "--stream" in sys.argv:
        save = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--save=")), None)
        stream(index, save=save)  # --save=DIR writes a native-pixel centre crop per request


if __name__ == "__main__":
    main()
