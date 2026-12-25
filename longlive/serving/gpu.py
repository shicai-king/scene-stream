"""Shared NVML readings for the benchmark and private inference servers."""

import ctypes as c

lib = c.CDLL("libnvidia-ml.so.1")


def nv(action, *args):
    code = getattr(lib, "nvml" + action)(*args)
    if code:
        raise RuntimeError(f"NVML {action}: {code}")


class Memory(c.Structure):
    _fields_ = [("version", c.c_uint)] + [
        (n, c.c_ulonglong) for n in ["total", "reserved", "free", "used"]
    ]


class Util(c.Structure):
    _fields_ = [("gpu", c.c_uint), ("memory", c.c_uint)]


class Process(c.Structure):
    _fields_ = [
        ("pid", c.c_uint),
        ("memory", c.c_ulonglong),
        ("gi", c.c_uint),
        ("ci", c.c_uint),
    ]


nv("Init_v2")


def gpu(i):
    dev = c.c_void_p()
    nv("DeviceGetHandleByIndex_v2", int(i), c.byref(dev))
    uid = c.create_string_buffer(100)
    nv("DeviceGetUUID", dev, uid, len(uid))
    return dev, uid.value.decode()


def read(dev):
    mem, u, power, clk, temp = Memory(), Util(), c.c_uint(), c.c_uint(), c.c_uint()
    mem.version = c.sizeof(mem) | (2 << 24)
    nv("DeviceGetMemoryInfo_v2", dev, c.byref(mem))
    nv("DeviceGetUtilizationRates", dev, c.byref(u))
    nv("DeviceGetPowerUsage", dev, c.byref(power))
    nv("DeviceGetClockInfo", dev, 0, c.byref(clk))
    nv("DeviceGetTemperature", dev, 0, c.byref(temp))
    pids = []
    for kind in ["Compute", "Graphics"]:
        cap = c.c_uint(128)
        procs = (Process * 128)()
        nv(f"DeviceGet{kind}RunningProcesses_v2", dev, c.byref(cap), procs)
        pids.extend(p.pid for p in procs[: cap.value])
    return [
        round(mem.used / 2**20, 2),
        u.gpu,
        u.memory,
        round(power.value / 1000, 2),
        clk.value,
        temp.value,
    ], set(pids)
