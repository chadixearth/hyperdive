"""Integration test verifying in-memory WinRT Windows.Media.Ocr on a GDI-rendered text patch."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

import numpy as np

from hyperdive.ocr import WinRtOcrEngine
from hyperdive.protocol import Rect


def _render_test_text_bgra(text: str, width: int = 420, height: int = 100) -> np.ndarray:
    """Render crisp black-on-white text into an in-memory BGRA numpy buffer using Win32 GDI."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    gdi32.SetTextColor.restype = wintypes.COLORREF
    gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.SetBkMode.restype = ctypes.c_int
    gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = wintypes.HFONT
    user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    user32.FillRect.restype = ctypes.c_int
    user32.DrawTextW.argtypes = [
        wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT,
    ]
    user32.DrawTextW.restype = ctypes.c_int

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    hdc = gdi32.CreateCompatibleDC(0)
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = width
    bmi.bmiHeader.biHeight = -height
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bits = ctypes.c_void_p()
    hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    old_bmp = gdi32.SelectObject(hdc, hbmp)

    white = gdi32.CreateSolidBrush(0x00FFFFFF)
    rc = wintypes.RECT(0, 0, width, height)
    user32.FillRect(hdc, ctypes.byref(rc), white)
    gdi32.DeleteObject(white)

    font = gdi32.CreateFontW(-34, 0, 0, 0, 700, 0, 0, 0, 0, 0, 0, 5, 0, "Segoe UI")
    old_font = gdi32.SelectObject(hdc, font)
    gdi32.SetTextColor(hdc, 0x00000000)
    gdi32.SetBkMode(hdc, 1)
    trc = wintypes.RECT(20, 20, width - 20, height - 20)
    user32.DrawTextW(hdc, text, -1, ctypes.byref(trc), 0)

    buf = (ctypes.c_ubyte * (width * height * 4)).from_address(bits.value)
    arr = np.ctypeslib.as_array(buf).reshape(height, width, 4).copy()
    arr[:, :, 3] = 255

    gdi32.SelectObject(hdc, old_font)
    gdi32.DeleteObject(font)
    gdi32.SelectObject(hdc, old_bmp)
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc)
    return arr


def test_winrt_ocr_recognizes_in_memory_dirty_rect() -> None:
    canvas = np.full((300, 600, 4), 255, dtype=np.uint8)
    patch = _render_test_text_bgra("SAVE SETTINGS")
    canvas[80:180, 100:520] = patch

    ocr = WinRtOcrEngine()
    try:
        nodes, elapsed_ms = ocr.recognize_region(canvas, Rect(100, 80, 420, 100), start_id=500)
    finally:
        ocr.close()

    combined = " ".join(n.name.upper() for n in nodes)
    assert "SAVE" in combined
    assert "SETTINGS" in combined
    assert all(n.src == "ocr" for n in nodes)
    assert all(n.rect.x >= 100 and n.rect.y >= 80 for n in nodes)
    assert elapsed_ms < 500.0
