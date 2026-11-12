"""Manga screentone descreen (t381/t384): dots/squares -> continuous gray.

Applied in-memory on source pages BEFORE layout scale. Does not modify files on disk.
Edge mask uses Sobel on a pre-blurred image so screen dots are not treated as line art.
"""
from __future__ import annotations

from typing import Any

import cv2
import numpy as np
from PIL import Image

# Tuned @ ~900x1280 source pages (t381 v1, validated on Samsung ML-2015 test sheet).
PRE_BLUR_SIGMA = 1.8
TONE_BLUR_SIGMA = 2.0
TONE_BOX = 5
MASK_BLUR_SIGMA = 1.5
EDGE_THRESH = 50.0
EDGE_DILATE = 1
INK_KEEP = 30.0
MEAN_LO, MEAN_HI = 18.0, 245.0
TEXTURE_KSIZE = 5
STD_THRESH = 6.0
MILD_STRENGTH = 0.85
TEX_STRENGTH_FLOOR = 0.55


def local_std(gray: np.ndarray, ksize: int) -> np.ndarray:
    g = gray.astype(np.float64)
    mean = cv2.blur(g, (ksize, ksize))
    mean_sq = cv2.blur(g * g, (ksize, ksize))
    return np.sqrt(np.maximum(mean_sq - mean * mean, 0.0)).astype(np.float32)


def descreen_gray(gray_u8: np.ndarray) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """Return (descreened_u8, mask_f, meta). gray_u8 is HxW uint8."""
    g = gray_u8.astype(np.float32)
    pre = cv2.GaussianBlur(g, (0, 0), PRE_BLUR_SIGMA)
    gx = cv2.Sobel(pre, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(pre, cv2.CV_32F, 0, 1, ksize=3)
    edge = cv2.magnitude(gx, gy)

    std = local_std(g, TEXTURE_KSIZE)
    mean = cv2.blur(g, (TEXTURE_KSIZE, TEXTURE_KSIZE))

    line = edge >= EDGE_THRESH
    if EDGE_DILATE > 0:
        ker = cv2.getStructuringElement(
            cv2.MORPH_ELLIPSE, (EDGE_DILATE * 2 + 1, EDGE_DILATE * 2 + 1)
        )
        line = cv2.dilate(line.astype(np.uint8), ker).astype(bool)
    ink = g <= INK_KEEP
    mid = (mean >= MEAN_LO) & (mean <= MEAN_HI)
    textured = std >= STD_THRESH

    strength = np.clip((std - STD_THRESH) / 20.0, 0.0, 1.0)
    mask_f = (mid & textured & ~line & ~ink).astype(np.float32) * np.maximum(
        strength, TEX_STRENGTH_FLOOR
    )
    mild = (mid & ~line & ~ink).astype(np.float32) * MILD_STRENGTH
    mask_f = np.maximum(mask_f, mild)
    mask_f = cv2.GaussianBlur(mask_f, (0, 0), MASK_BLUR_SIGMA)
    mask_f = np.clip(mask_f, 0.0, 1.0)
    mask_f[line | ink] = 0.0

    low = cv2.GaussianBlur(g, (0, 0), TONE_BLUR_SIGMA)
    if TONE_BOX and TONE_BOX >= 3:
        low = cv2.blur(low, (TONE_BOX, TONE_BOX))
    out = g * (1.0 - mask_f) + low * mask_f
    out_u8 = np.clip(out + 0.5, 0, 255).astype(np.uint8)
    meta = {
        "pre_blur_sigma": PRE_BLUR_SIGMA,
        "tone_blur_sigma": TONE_BLUR_SIGMA,
        "tone_box": TONE_BOX,
        "mask_blur_sigma": MASK_BLUR_SIGMA,
        "edge_thresh": EDGE_THRESH,
        "edge_dilate": EDGE_DILATE,
        "ink_keep": INK_KEEP,
        "texture_ksize": TEXTURE_KSIZE,
        "std_thresh": STD_THRESH,
        "mild_strength": MILD_STRENGTH,
        "mean_band": [MEAN_LO, MEAN_HI],
        "mask_mean": float(mask_f.mean()),
        "mask_gt_0_5": float((mask_f > 0.5).mean()),
    }
    return out_u8, mask_f, meta


def descreen_pil(im: Image.Image) -> Image.Image:
    """Descreen a PIL image; returns same mode (L or RGB). Size unchanged."""
    if im.mode == "L":
        out, _, _ = descreen_gray(np.asarray(im))
        return Image.fromarray(out, mode="L")
    rgb = im.convert("RGB")
    gray = np.asarray(rgb.convert("L"))
    out, _, _ = descreen_gray(gray)
    # keep RGB for layout pipeline (repeat gray into 3 channels)
    return Image.merge("RGB", [Image.fromarray(out, mode="L")] * 3)


def maybe_descreen(im: Image.Image, enabled: bool) -> Image.Image:
    """No-op when disabled; otherwise descreen in-memory."""
    if not enabled:
        return im
    return descreen_pil(im)


# --- t449: масштабируемый descreen (константы × height/1280, край на родном размере) ---
SCALE_REF_H = 1280


def odd_ksize(n: float, minv: int = 3) -> int:
    n = max(minv, int(round(n)))
    return n + (n % 2 == 0)


def scale_s(width: int, height: int, scale_ref_h: int = SCALE_REF_H) -> float:
    """s = height/1280. Разворот той же плотности, что одинарная страница той же высоты."""
    del width
    return float(height) / float(scale_ref_h or SCALE_REF_H)


def flatten_rgb(im: Image.Image) -> Image.Image:
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.getchannel("A"))
        return bg
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def descreen_gray_scaled(gray_u8: np.ndarray, s: float | None = None, params: dict | None = None):
    """Окна × s; край (PRE_BLUR/THRESH/DILATE) на родном размере, если edge_at_native."""
    p = dict(
        pre_blur_sigma=PRE_BLUR_SIGMA, tone_blur_sigma=TONE_BLUR_SIGMA, tone_box=TONE_BOX,
        mask_blur_sigma=MASK_BLUR_SIGMA, edge_thresh=EDGE_THRESH, edge_dilate=EDGE_DILATE,
        ink_keep=INK_KEEP, mean_lo=MEAN_LO, mean_hi=MEAN_HI, texture_ksize=TEXTURE_KSIZE,
        std_thresh=STD_THRESH, mild_strength=MILD_STRENGTH, tex_strength_floor=TEX_STRENGTH_FLOOR,
        scale_ref_h=SCALE_REF_H, edge_at_native=True,
    )
    if params:
        p.update({k: params[k] for k in params if params[k] is not None})
    g = gray_u8.astype(np.float32)
    h, w = g.shape[:2]
    if s is None:
        s = scale_s(w, h, int(p.get("scale_ref_h") or SCALE_REF_H))
    s = float(s)
    pre_sigma = float(p["pre_blur_sigma"])
    edge_thresh = float(p["edge_thresh"])
    dil = int(p["edge_dilate"])
    if not p.get("edge_at_native", True):
        pre_sigma *= s
        edge_thresh *= s
        dil = int(round(dil * s)) if dil else 0
    pre = cv2.GaussianBlur(g, (0, 0), pre_sigma)
    gx = cv2.Sobel(pre, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(pre, cv2.CV_32F, 0, 1, ksize=3)
    line = cv2.magnitude(gx, gy) >= edge_thresh
    if dil > 0:
        ker = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (dil * 2 + 1, dil * 2 + 1))
        line = cv2.dilate(line.astype(np.uint8), ker).astype(bool)
    ink = g <= float(p["ink_keep"])
    tex = odd_ksize(float(p["texture_ksize"]) * s)
    tone_s = float(p["tone_blur_sigma"]) * s
    box = odd_ksize(float(p["tone_box"]) * s)
    mask_s = float(p["mask_blur_sigma"]) * s
    gf = g.astype(np.float64)
    mean = cv2.blur(gf, (tex, tex))
    std = np.sqrt(np.maximum(cv2.blur(gf * gf, (tex, tex)) - mean * mean, 0.0)).astype(np.float32)
    mean = mean.astype(np.float32)
    mid = (mean >= float(p["mean_lo"])) & (mean <= float(p["mean_hi"]))
    strength = np.clip((std - float(p["std_thresh"])) / 20.0, 0.0, 1.0)
    mask_f = (mid & (std >= float(p["std_thresh"])) & ~line & ~ink).astype(np.float32) * np.maximum(
        strength, float(p["tex_strength_floor"])
    )
    mild = (mid & ~line & ~ink).astype(np.float32) * float(p["mild_strength"])
    mask_f = np.maximum(mask_f, mild)
    mask_f = cv2.GaussianBlur(mask_f, (0, 0), mask_s)
    mask_f = np.clip(mask_f, 0.0, 1.0)
    mask_f[line | ink] = 0.0
    low = cv2.GaussianBlur(g, (0, 0), tone_s)
    if box >= 3:
        low = cv2.blur(low, (box, box))
    out = np.clip(g * (1.0 - mask_f) + low * mask_f + 0.5, 0, 255).astype(np.uint8)
    meta = dict(
        s=s, pre_blur_sigma_edge=pre_sigma, edge_thresh=edge_thresh, edge_dilate=dil,
        tone_blur_sigma=tone_s, tone_box=box, mask_blur_sigma=mask_s, texture_ksize=tex,
        std_thresh=float(p["std_thresh"]), mask_mean=float(mask_f.mean()),
        mask_gt_0_5=float((mask_f > 0.5).mean()), edge_at_native=bool(p.get("edge_at_native", True)),
        scale_ref_h=int(p.get("scale_ref_h") or SCALE_REF_H),
    )
    return out, mask_f, meta


def descreen_pil_scaled(im: Image.Image, params: dict | None = None) -> tuple[Image.Image, dict]:
    rgb = flatten_rgb(im)
    gray = np.asarray(rgb.convert("L"))
    out, _, meta = descreen_gray_scaled(gray, params=params)
    return Image.merge("RGB", [Image.fromarray(out, mode="L")] * 3), meta
