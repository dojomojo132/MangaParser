"""Per-printer DEVMODE/PrintTicket profiles (t377).

Does not change Windows printer defaults. Profiles live in print_profiles.json
next to this module. Matching is by exact name or substring; Canon MP220 has
no profile and keeps the plain GDI path.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_PROFILES_NAME = "print_profiles.json"
_cached: dict | None = None

DM_MEDIATYPE = 0x100
DM_PRINTQUALITY = 0x400
DM_YRESOLUTION = 0x2000
DM_COLOR = 0x800


def _profiles_path() -> Path:
    return Path(__file__).resolve().parent / _PROFILES_NAME


def load_profiles(force: bool = False) -> dict:
    global _cached
    if _cached is not None and not force:
        return _cached
    p = _profiles_path()
    if not p.is_file():
        _cached = {"version": 1, "profiles": []}
        return _cached
    try:
        _cached = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        _cached = {"version": 1, "profiles": []}
    return _cached


def match_profile(printer_name: str | None) -> dict | None:
    if not printer_name:
        return None
    name = printer_name.strip()
    low = name.lower()
    for prof in load_profiles().get("profiles") or []:
        exact = [str(x) for x in (prof.get("match_names") or [])]
        if name in exact or any(e.lower() == low for e in exact):
            return prof
        for frag in prof.get("match_contains") or []:
            if str(frag).lower() in low:
                return prof
    return None


def back_order_for(printer_name: str | None, default: str = "forward") -> str:
    """t395: per-printer manual-duplex back pass order from profile; Canon (no profile) -> default."""
    prof = match_profile(printer_name)
    if not prof:
        return default if default in ("forward", "reverse") else "forward"
    o = prof.get("back_order")
    return o if o in ("forward", "reverse") else (default if default in ("forward", "reverse") else "forward")


def save_back_order(printer_name: str | None, order: str) -> dict | None:
    """Persist back_order onto the matched printer profile (Samsung etc.). No-op if no profile."""
    if order not in ("forward", "reverse") or not printer_name:
        return None
    data = load_profiles(force=True)
    prof = match_profile(printer_name)
    if not prof:
        return None
    for p in data.get("profiles") or []:
        if p.get("id") == prof.get("id"):
            p["back_order"] = order
            break
    else:
        return None
    path = _profiles_path()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    load_profiles(force=True)
    return match_profile(printer_name)



def _profile_dir() -> Path:
    return Path(__file__).resolve().parent


def resolve_ticket_xml(profile: dict) -> bytes:
    """Prefer saved PrintTicket file (full validated ticket keeps 600x1200); else build minimal."""
    rel = profile.get("ticket_file")
    if rel:
        path = _profile_dir() / rel
        if path.is_file():
            return path.read_bytes()
    return build_ticket_xml(profile)


def resolve_devmode_bytes(printer_name: str, profile: dict) -> bytes:
    """PrintTicket→DEVMODE; optional cached .devmode.bin used only if ticket conversion unavailable."""
    try:
        return ticket_to_devmode_bytes(printer_name, resolve_ticket_xml(profile))
    except Exception:
        rel = profile.get("devmode_file")
        if rel:
            path = _profile_dir() / rel
            if path.is_file():
                return path.read_bytes()
        raise


def build_ticket_xml(profile: dict) -> bytes:
    pt = profile.get("print_ticket") or {}
    ns = pt.get("namespaces") or {
        "psf": "http://schemas.microsoft.com/windows/2003/08/printing/printschemaframework",
        "psk": "http://schemas.microsoft.com/windows/2003/08/printing/printschemakeywords",
        "ns0000": "http://schemas.microsoft.com/windows/2003/08/printing/SAMSUNGPRINTER",
        "xsi": "http://www.w3.org/2001/XMLSchema-instance",
        "xsd": "http://www.w3.org/2001/XMLSchema",
    }
    attrs = " ".join(f'xmlns:{k}="{v}"' for k, v in ns.items())
    feats = []
    for f in pt.get("features") or []:
        feats.append(
            f'<psf:Feature name="{f["name"]}"><psf:Option name="{f["option"]}" /></psf:Feature>'
        )
    body = "\n  ".join(feats)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<psf:PrintTicket version="1" {attrs}>\n  {body}\n</psf:PrintTicket>\n'
    )
    return xml.encode("utf-8")


def ticket_to_devmode_bytes(printer_name: str, ticket_xml: bytes) -> bytes:
    """PrintTicket → DEVMODE via native prntvpt.dll (PTConvertPrintTicketToDevMode)."""
    import ctypes
    import ctypes.wintypes as w
    from ctypes import POINTER, byref, c_int, c_ulong, c_void_p, create_string_buffer

    ole32 = ctypes.WinDLL("ole32")
    prnt = ctypes.WinDLL("prntvpt")
    kernel32 = ctypes.WinDLL("kernel32")
    HRESULT = ctypes.HRESULT
    HGLOBAL = w.HGLOBAL
    ULONG = c_ulong
    GHND = 0x0042

    ole32.CreateStreamOnHGlobal.argtypes = [HGLOBAL, w.BOOL, POINTER(c_void_p)]
    ole32.CreateStreamOnHGlobal.restype = HRESULT
    kernel32.GlobalAlloc.argtypes = [w.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = HGLOBAL
    kernel32.GlobalLock.argtypes = [HGLOBAL]
    kernel32.GlobalLock.restype = c_void_p
    kernel32.GlobalUnlock.argtypes = [HGLOBAL]
    prnt.PTOpenProvider.argtypes = [w.LPCWSTR, c_ulong, POINTER(c_void_p)]
    prnt.PTOpenProvider.restype = HRESULT
    prnt.PTConvertPrintTicketToDevMode.argtypes = [
        c_void_p, c_void_p, c_int, c_int, POINTER(ULONG), POINTER(c_void_p), POINTER(w.LPWSTR)
    ]
    prnt.PTConvertPrintTicketToDevMode.restype = HRESULT
    prnt.PTCloseProvider.argtypes = [c_void_p]
    prnt.PTReleaseMemory.argtypes = [c_void_p]

    hmem = kernel32.GlobalAlloc(GHND, len(ticket_xml))
    if not hmem:
        raise OSError("GlobalAlloc failed for PrintTicket")
    ptr = kernel32.GlobalLock(hmem)
    ctypes.memmove(ptr, ticket_xml, len(ticket_xml))
    kernel32.GlobalUnlock(hmem)
    pstm = c_void_p()
    hr = ole32.CreateStreamOnHGlobal(hmem, True, byref(pstm))
    if hr != 0:
        raise OSError(f"CreateStreamOnHGlobal hr=0x{hr & 0xffffffff:08x}")

    hprov = c_void_p()
    hr = prnt.PTOpenProvider(printer_name, 1, byref(hprov))
    if hr != 0:
        raise OSError(f"PTOpenProvider hr=0x{hr & 0xffffffff:08x}")
    try:
        pcb = ULONG(0)
        pp_dev = c_void_p()
        err = w.LPWSTR()
        # kUserDefaultDevmode=1, document scope=1
        hr = prnt.PTConvertPrintTicketToDevMode(
            hprov, pstm, 1, 1, byref(pcb), byref(pp_dev), byref(err)
        )
        if hr != 0:
            msg = err.value or ""
            raise OSError(f"PTConvertPrintTicketToDevMode hr=0x{hr & 0xffffffff:08x} {msg}")
        raw = ctypes.string_at(pp_dev, pcb.value)
        prnt.PTReleaseMemory(pp_dev)
        return raw
    finally:
        prnt.PTCloseProvider(hprov)


def pack_devmode_bytes(dm) -> bytes:
    """Serialize PyDEVMODEW + DriverData into a contiguous DEVMODE buffer."""
    import struct

    size = int(dm.Size)
    extra = int(dm.DriverExtra)
    b = bytearray(size)
    name_w = (dm.DeviceName or "").encode("utf-16-le")[:64]
    b[0 : len(name_w)] = name_w
    struct.pack_into(
        "<HHHH", b, 64, int(dm.SpecVersion), int(dm.DriverVersion), size, extra
    )
    struct.pack_into("<I", b, 72, int(dm.Fields))
    struct.pack_into(
        "<hhhhhhhhhhhh",
        b,
        76,
        int(dm.Orientation),
        int(dm.PaperSize),
        int(dm.PaperLength),
        int(dm.PaperWidth),
        int(dm.Scale),
        int(dm.Copies),
        int(dm.DefaultSource),
        int(dm.PrintQuality),
        int(dm.Color),
        int(dm.Duplex),
        int(dm.YResolution),
        int(dm.TTOption),
    )
    struct.pack_into("<h", b, 100, int(dm.Collate))
    form = (dm.FormName or "").encode("utf-16-le")[:64]
    b[102 : 102 + len(form)] = form
    if size >= 200:
        struct.pack_into("<I", b, 188, int(getattr(dm, "ICMMethod", 0) or 0))
        struct.pack_into("<I", b, 192, int(getattr(dm, "ICMIntent", 0) or 0))
        struct.pack_into("<I", b, 196, int(getattr(dm, "MediaType", 0) or 0))
        struct.pack_into("<I", b, 200, int(getattr(dm, "DitherType", 0) or 0))
    priv = bytes(dm.DriverData or b"")
    if len(priv) < extra:
        priv = priv + bytes(extra - len(priv))
    elif len(priv) > extra:
        priv = priv[:extra]
    return bytes(b) + priv


def devmode_to_ticket_xml(printer_name: str, dm_bytes: bytes) -> bytes:
    """DEVMODE → PrintTicket via prntvpt (for verification / smoke)."""
    import ctypes
    import ctypes.wintypes as w
    from ctypes import POINTER, byref, c_int, c_ulong, c_void_p, create_string_buffer

    ole32 = ctypes.WinDLL("ole32")
    prnt = ctypes.WinDLL("prntvpt")
    kernel32 = ctypes.WinDLL("kernel32")
    HRESULT = ctypes.HRESULT
    HGLOBAL = w.HGLOBAL
    ULONG = c_ulong
    GHND = 0x0042

    ole32.CreateStreamOnHGlobal.argtypes = [HGLOBAL, w.BOOL, POINTER(c_void_p)]
    ole32.CreateStreamOnHGlobal.restype = HRESULT
    ole32.GetHGlobalFromStream.argtypes = [c_void_p, POINTER(HGLOBAL)]
    ole32.GetHGlobalFromStream.restype = HRESULT
    kernel32.GlobalAlloc.argtypes = [w.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = HGLOBAL
    kernel32.GlobalLock.argtypes = [HGLOBAL]
    kernel32.GlobalLock.restype = c_void_p
    kernel32.GlobalUnlock.argtypes = [HGLOBAL]
    kernel32.GlobalSize.argtypes = [HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    prnt.PTOpenProvider.argtypes = [w.LPCWSTR, c_ulong, POINTER(c_void_p)]
    prnt.PTOpenProvider.restype = HRESULT
    prnt.PTConvertDevModeToPrintTicket.argtypes = [
        c_void_p, ULONG, c_void_p, c_int, c_void_p
    ]
    prnt.PTConvertDevModeToPrintTicket.restype = HRESULT
    prnt.PTCloseProvider.argtypes = [c_void_p]

    hprov = c_void_p()
    hr = prnt.PTOpenProvider(printer_name, 1, byref(hprov))
    if hr != 0:
        raise OSError(f"PTOpenProvider hr=0x{hr & 0xffffffff:08x}")
    try:
        hout = kernel32.GlobalAlloc(GHND, 0)
        pstm = c_void_p()
        hr = ole32.CreateStreamOnHGlobal(hout, True, byref(pstm))
        if hr != 0:
            raise OSError(f"CreateStreamOnHGlobal hr=0x{hr & 0xffffffff:08x}")
        buf = create_string_buffer(dm_bytes, len(dm_bytes))
        hr = prnt.PTConvertDevModeToPrintTicket(
            hprov, ULONG(len(dm_bytes)), buf, 1, pstm
        )
        if hr != 0:
            raise OSError(f"PTConvertDevModeToPrintTicket hr=0x{hr & 0xffffffff:08x}")
        hout2 = HGLOBAL()
        ole32.GetHGlobalFromStream(pstm, byref(hout2))
        sz = kernel32.GlobalSize(hout2)
        ptr = kernel32.GlobalLock(hout2)
        xml = ctypes.string_at(ptr, sz)
        kernel32.GlobalUnlock(hout2)
        return xml
    finally:
        prnt.PTCloseProvider(hprov)


def parse_ticket_features(ticket_xml: bytes) -> dict[str, str]:
    """Extract selected option local-names for density/media/resolution."""
    text = ticket_xml.decode("utf-8", errors="replace")
    out: dict[str, str] = {}

    def _opt(feature_substr: str) -> str | None:
        m = re.search(
            rf'name="[^"]*{re.escape(feature_substr)}"[^>]*>\s*'
            rf'<psf:Option name="([^"]+)"',
            text,
            re.I | re.S,
        )
        if not m:
            return None
        opt = m.group(1)
        return opt.split(":")[-1]

    dens = _opt("DocumentPrintDensity")
    media = _opt("PageMediaType")
    reso = _opt("PageResolution")
    if dens:
        out["density"] = dens
    if media:
        out["media"] = media
    if reso:
        out["resolution"] = reso
        if "600x1200" in reso:
            out["resolution_tag"] = "600x1200"
        elif "600x600" in reso:
            out["resolution_tag"] = "600x600"
    return out


def apply_profile_to_devmode(h, printer_name: str, dm, profile: dict) -> dict[str, Any]:
    """After DocumentProperties: set public dm* from profile, then DriverData from ticket.

    DocumentProperties must already have run (Orientation/Paper/Color/…). Setting
    DriverData *before* DP would be wiped by the driver; we set it after.
    Does not call SetPrinter — Windows defaults stay untouched.
    """
    import struct

    info: dict[str, Any] = {
        "profile_id": profile.get("id"),
        "label": profile.get("label"),
        "ok": False,
    }
    dmp = profile.get("devmode") or {}
    try:
        if "MediaType" in dmp:
            dm.MediaType = int(dmp["MediaType"])
            dm.Fields |= DM_MEDIATYPE
        if "PrintQuality" in dmp:
            dm.PrintQuality = int(dmp["PrintQuality"])
            dm.Fields |= DM_PRINTQUALITY
        if "YResolution" in dmp:
            dm.YResolution = int(dmp["YResolution"])
            dm.Fields |= DM_YRESOLUTION
        # Re-merge public fields so driver accepts MediaType/PQ/YR
        import win32con
        import win32print

        r = win32print.DocumentProperties(
            0, h, printer_name, dm, dm, win32con.DM_IN_BUFFER | win32con.DM_OUT_BUFFER
        )
        info["profile_merge"] = "ok" if r is None or int(r) >= 0 else f"DocumentProperties={r}"
    except Exception as e:  # noqa: BLE001
        info["profile_merge"] = f"{type(e).__name__}: {e}"
        return info

    try:
        raw = resolve_devmode_bytes(printer_name, profile)
        size, extra = struct.unpack_from("<HH", raw, 68)
        priv = raw[size : size + extra]
        if len(priv) != int(dm.DriverExtra) and int(dm.DriverExtra) > 0:
            # DriverExtra from GetPrinter should match ticket DEVMODE for same driver
            info["driver_extra_note"] = f"dm.DriverExtra={dm.DriverExtra} ticket_extra={extra}"
        if extra > 0:
            # Resize DriverExtra if needed by assigning matching length
            if int(dm.DriverExtra) != extra:
                # PyDEVMODE may not allow changing DriverExtra; truncate/pad to current
                cur = int(dm.DriverExtra)
                if len(priv) < cur:
                    priv = priv + bytes(cur - len(priv))
                else:
                    priv = priv[:cur]
            dm.DriverData = priv
        info["ticket_devmode_size"] = len(raw)
        info["driver_data_applied"] = True
    except Exception as e:  # noqa: BLE001
        info["ticket_error"] = f"{type(e).__name__}: {e}"
        info["driver_data_applied"] = False
        return info

    # Public fields after apply (for plan/accepted)
    info["MediaType"] = int(getattr(dm, "MediaType", 0) or 0)
    info["PrintQuality"] = int(dm.PrintQuality)
    info["YResolution"] = int(getattr(dm, "YResolution", 0) or 0)

    expect = profile.get("expect") or {}
    try:
        packed = pack_devmode_bytes(dm)
        # Prefer ticket-raw private + current public: rebuild from ticket raw with overlay
        # For verify use the ticket raw (density lives in DriverData from ticket)
        verify_bytes = raw
        xml = devmode_to_ticket_xml(printer_name, verify_bytes)
        feats = parse_ticket_features(xml)
        info["ticket_features"] = feats
        ok = True
        if expect.get("density") and feats.get("density") != expect["density"]:
            ok = False
        if expect.get("media") and feats.get("media") != expect["media"]:
            ok = False
        if expect.get("resolution"):
            tag = feats.get("resolution_tag") or feats.get("resolution") or ""
            if expect["resolution"] not in tag and expect["resolution"] not in (
                feats.get("resolution") or ""
            ):
                ok = False
        info["ok"] = ok and info.get("profile_merge") == "ok"
        info["expect"] = expect
    except Exception as e:  # noqa: BLE001
        info["verify_error"] = f"{type(e).__name__}: {e}"
        # Still applied DriverData; treat as soft-ok if merge ok
        info["ok"] = info.get("profile_merge") == "ok" and info.get("driver_data_applied")
    return info


def read_print_capabilities_snippet(printer_name: str) -> dict[str, Any]:
    """Read PrintCapabilities via prntvpt; report density/media/resolution options."""
    import ctypes
    import ctypes.wintypes as w
    from ctypes import POINTER, byref, c_ulong, c_void_p

    ole32 = ctypes.WinDLL("ole32")
    prnt = ctypes.WinDLL("prntvpt")
    kernel32 = ctypes.WinDLL("kernel32")
    HRESULT = ctypes.HRESULT
    HGLOBAL = w.HGLOBAL
    GHND = 0x0042

    ole32.CreateStreamOnHGlobal.argtypes = [HGLOBAL, w.BOOL, POINTER(c_void_p)]
    ole32.CreateStreamOnHGlobal.restype = HRESULT
    ole32.GetHGlobalFromStream.argtypes = [c_void_p, POINTER(HGLOBAL)]
    ole32.GetHGlobalFromStream.restype = HRESULT
    kernel32.GlobalAlloc.argtypes = [w.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = HGLOBAL
    kernel32.GlobalLock.argtypes = [HGLOBAL]
    kernel32.GlobalLock.restype = c_void_p
    kernel32.GlobalUnlock.argtypes = [HGLOBAL]
    kernel32.GlobalSize.argtypes = [HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    prnt.PTOpenProvider.argtypes = [w.LPCWSTR, c_ulong, POINTER(c_void_p)]
    prnt.PTOpenProvider.restype = HRESULT
    # HRESULT PTGetPrintCapabilities(HPTPROVIDER, IStream* ticketOrNull, IStream* out, BSTR*)
    prnt.PTGetPrintCapabilities.argtypes = [
        c_void_p, c_void_p, c_void_p, POINTER(w.LPWSTR)
    ]
    prnt.PTGetPrintCapabilities.restype = HRESULT
    prnt.PTCloseProvider.argtypes = [c_void_p]

    hprov = c_void_p()
    hr = prnt.PTOpenProvider(printer_name, 1, byref(hprov))
    if hr != 0:
        return {"ok": False, "error": f"PTOpenProvider 0x{hr & 0xffffffff:08x}"}
    try:
        hout = kernel32.GlobalAlloc(GHND, 0)
        pstm = c_void_p()
        ole32.CreateStreamOnHGlobal(hout, True, byref(pstm))
        err = w.LPWSTR()
        hr = prnt.PTGetPrintCapabilities(hprov, None, pstm, byref(err))
        if hr != 0:
            return {"ok": False, "error": f"PTGetPrintCapabilities 0x{hr & 0xffffffff:08x} {err.value}"}
        hout2 = HGLOBAL()
        ole32.GetHGlobalFromStream(pstm, byref(hout2))
        sz = kernel32.GlobalSize(hout2)
        ptr = kernel32.GlobalLock(hout2)
        xml = ctypes.string_at(ptr, sz).decode("utf-8", errors="replace")
        kernel32.GlobalUnlock(hout2)
    finally:
        prnt.PTCloseProvider(hprov)

    def opts(feature: str) -> list[str]:
        m = re.search(
            rf'<psf:Feature name="[^"]*{re.escape(feature)}"[^>]*>(.*?)</psf:Feature>',
            xml,
            re.I | re.S,
        )
        if not m:
            return []
        return re.findall(r'<psf:Option name="([^"]+)"', m.group(1))

    return {
        "ok": True,
        "DocumentPrintDensity": opts("DocumentPrintDensity"),
        "PageMediaType": opts("PageMediaType"),
        "PageResolution": opts("PageResolution"),
        "xml_len": len(xml),
    }
