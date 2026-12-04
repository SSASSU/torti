r"""CPU use per thread of a running process, by the module each thread started in (Windows).

Tells apart OpenCV's worker pool (cv2.pyd), Qt's pool (Qt6Core.dll), DirectShow capture (qcap.dll),
Python threads (ucrtbase.dll) and the GUI thread (python.exe), which Task Manager lumps together.
Torti runs as a child of the venv launcher: give the python.exe that has many threads.

    .venv\Scripts\python spike\thread_cpu.py PID [seconds]
"""
import ctypes
import sys
import time
from ctypes import wintypes

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")
psapi = ctypes.WinDLL("psapi", use_last_error=True)

PID = int(sys.argv[1])
SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 8.0
TH32CS_SNAPTHREAD = 0x4
THREAD_QUERY_INFORMATION = 0x40
PROCESS_QUERY_INFORMATION, PROCESS_VM_READ = 0x400, 0x10


class THREADENTRY32(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ThreadID", wintypes.DWORD),
                ("th32OwnerProcessID", wintypes.DWORD), ("tpBasePri", wintypes.LONG),
                ("tpDeltaPri", wintypes.LONG), ("dwFlags", wintypes.DWORD)]


class MODULEINFO(ctypes.Structure):
    _fields_ = [("lpBaseOfDll", ctypes.c_void_p), ("SizeOfImage", wintypes.DWORD), ("EntryPoint", ctypes.c_void_p)]


k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
k32.OpenThread.restype = wintypes.HANDLE
k32.OpenProcess.restype = wintypes.HANDLE
k32.CloseHandle.argtypes = [wintypes.HANDLE]
k32.Thread32First.argtypes = k32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
k32.GetThreadTimes.argtypes = [wintypes.HANDLE] + [ctypes.c_void_p] * 4
k32.GetThreadDescription.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
k32.GetThreadDescription.restype = ctypes.c_long
psapi.EnumProcessModulesEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
psapi.GetModuleInformation.argtypes = [wintypes.HANDLE, wintypes.HMODULE, ctypes.c_void_p, wintypes.DWORD]
psapi.GetModuleBaseNameW.argtypes = [wintypes.HANDLE, wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
ntdll.NtQueryInformationThread.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p]


def thread_ids():
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    te = THREADENTRY32()
    te.dwSize = ctypes.sizeof(te)
    ids = []
    ok = k32.Thread32First(snap, ctypes.byref(te))
    while ok:
        if te.th32OwnerProcessID == PID:
            ids.append(te.th32ThreadID)
        ok = k32.Thread32Next(snap, ctypes.byref(te))
    k32.CloseHandle(snap)
    return ids


def modules():
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, PID)
    arr = (wintypes.HMODULE * 2048)()
    need = wintypes.DWORD()
    psapi.EnumProcessModulesEx(h, arr, ctypes.sizeof(arr), ctypes.byref(need), 3)
    out = []
    for i in range(need.value // ctypes.sizeof(wintypes.HMODULE)):
        mi = MODULEINFO()
        psapi.GetModuleInformation(h, arr[i], ctypes.byref(mi), ctypes.sizeof(mi))
        name = ctypes.create_unicode_buffer(260)
        psapi.GetModuleBaseNameW(h, arr[i], name, 260)
        out.append((mi.lpBaseOfDll or 0, (mi.lpBaseOfDll or 0) + mi.SizeOfImage, name.value))
    k32.CloseHandle(h)
    return out


def info(tid):
    h = k32.OpenThread(THREAD_QUERY_INFORMATION, False, tid)
    if not h:
        return None, None, ""
    addr = ctypes.c_void_p()
    ntdll.NtQueryInformationThread(h, 9, ctypes.byref(addr), ctypes.sizeof(addr), None)
    c, e, kt, ut = (wintypes.FILETIME() for _ in range(4))
    k32.GetThreadTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut))
    desc = ctypes.c_wchar_p()
    try:
        if k32.GetThreadDescription(h, ctypes.byref(desc)) >= 0 and desc.value:
            name = desc.value
        else:
            name = ""
    except AttributeError:
        name = ""
    k32.CloseHandle(h)
    cpu = ((kt.dwHighDateTime << 32 | kt.dwLowDateTime) + (ut.dwHighDateTime << 32 | ut.dwLowDateTime)) / 1e7
    return addr.value or 0, cpu, name


mods = modules()


def where(addr):
    for lo, hi, name in mods:
        if lo <= addr < hi:
            return f"{name}+0x{addr - lo:x}"
    return f"0x{addr:x}"


before = {t: info(t) for t in thread_ids()}
time.sleep(SECONDS)
rows = []
for t in thread_ids():
    addr, cpu, name = info(t)
    if addr is None:
        continue
    busy = (cpu - (before.get(t, (0, 0.0, ""))[1] or 0.0)) / SECONDS
    rows.append((busy, t, where(addr), name))
rows.sort(reverse=True)
print(f"{'busy':>6} {'tid':>6}  start module / description")
for busy, t, mod, name in rows[:24]:
    print(f"{busy:6.3f} {t:6}  {mod}  {name}")
print(f"sum {sum(r[0] for r in rows):.2f} cores over {len(rows)} threads")
groups = {}
for busy, t, mod, name in rows:
    key = mod.split("+")[0]
    n, b = groups.get(key, (0, 0.0))
    groups[key] = (n + 1, b + busy)
for key, (n, b) in sorted(groups.items(), key=lambda kv: -kv[1][1]):
    print(f"  {b:5.2f} cores  {n:3} threads  {key}")
