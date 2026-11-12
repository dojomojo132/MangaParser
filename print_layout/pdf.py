"""Минимальный PDF-писатель: одна JPEG-картинка на страницу, MediaBox точно A4 альбом."""
from __future__ import annotations

import io
from pathlib import Path

MM_TO_PT = 72 / 25.4


def write_pdf(path: Path, images, page_w_mm: float = 297.0, page_h_mm: float = 210.0,
              title: str = "", quality: int = 92) -> None:
    """images: список PIL.Image (RGB). Каждая растягивается на всю страницу ровно page_w×page_h мм."""
    pw, ph = page_w_mm * MM_TO_PT, page_h_mm * MM_TO_PT
    objs: list[bytes] = []  # objs[i] -> объект номер i+1

    def add(data: bytes) -> int:
        objs.append(data)
        return len(objs)

    add(b"")  # 1: каталог (заполним позже)
    add(b"")  # 2: дерево страниц
    kids = []
    for im in images:
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=quality, subsampling=0, dpi=(300, 300))
        jpg = buf.getvalue()
        img_id = add(
            b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceRGB "
            b"/BitsPerComponent 8 /Filter /DCTDecode /Length %d >>\nstream\n" % (im.width, im.height, len(jpg))
            + jpg + b"\nendstream")
        content = b"q %.4f 0 0 %.4f 0 0 cm /Im0 Do Q" % (pw, ph)
        c_id = add(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        p_id = add(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.4f %.4f] /Resources << /XObject << /Im0 %d 0 R >> >> "
            b"/Contents %d 0 R >>" % (pw, ph, img_id, c_id))
        kids.append(p_id)
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R /ViewerPreferences << /PrintScaling /None >> >>"
    objs[1] = (b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids) +
               b"] /Count %d >>" % len(kids))
    safe_title = title.encode("utf-16-be")
    info_id = add(b"<< /Title <FEFF" + safe_title.hex().upper().encode() + b"> /Producer (MangaParser print_layout) >>")

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, data in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + data + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, info_id, xref))
    Path(path).write_bytes(out.getvalue())



# --- t449: точка в точку DeviceGray Flate (1/8 бит) или готовый JPEG ---
import zlib as _zlib


def flate(data: bytes, level: int = 9) -> bytes:
    return _zlib.compress(data, level)


def pack_bits_row(arr01):
    import numpy as np
    h, w = arr01.shape
    pad = (8 - (w % 8)) % 8
    if pad:
        arr01 = np.pad(arr01, ((0, 0), (0, pad)), constant_values=0)
    return np.packbits(arr01, axis=1).tobytes()


def encode_gray1(arr255) -> bytes:
    import numpy as np
    bits = (arr255 > 127).astype(np.uint8)
    return flate(pack_bits_row(bits))


def encode_gray8(arr255) -> bytes:
    import numpy as np
    return flate(np.ascontiguousarray(arr255, dtype=np.uint8).tobytes())


def jpeg_image_obj(im, x_px: int, y_px: int, dpi: int = 300, quality: int = 92) -> dict:
    from PIL import Image
    buf = io.BytesIO()
    rgb = im.convert("RGB")
    rgb.save(buf, format="JPEG", quality=quality, subsampling=0, dpi=(dpi, dpi))
    return {"data": buf.getvalue(), "w": rgb.width, "h": rgb.height, "bpc": 8, "cs": "DeviceRGB",
            "filter": "jpeg", "x_px": int(x_px), "y_px": int(y_px), "dpi": int(dpi)}


def write_images_pdf(path: Path, pages: list, page_w_mm: float = 297.0, page_h_mm: float = 210.0) -> None:
    """Страница — список изображений {data,w,h,bpc,cs,x_px,y_px,dpi,filter?} сверху-слева, 1 px = 1/dpi дюйма."""
    path = Path(path)
    page_w_pt = page_w_mm * MM_TO_PT
    page_h_pt = page_h_mm * MM_TO_PT
    objs: list[bytes] = []

    def add(obj: bytes) -> int:
        objs.append(obj)
        return len(objs)

    catalog_id = add(b"placeholder")
    pages_id = add(b"placeholder")
    page_ids = []
    for page_imgs in pages:
        img_ids = []
        for im in page_imgs:
            stream = im["data"]
            filt = im.get("filter") or "flate"
            filt_name = "DCTDecode" if filt == "jpeg" else "FlateDecode"
            dict_h = (
                f"<< /Type /XObject /Subtype /Image /Width {im['w']} /Height {im['h']} "
                f"/ColorSpace /{im['cs']} /BitsPerComponent {im['bpc']} /Filter /{filt_name} "
                f"/Length {len(stream)} >>"
            )
            img_ids.append(add(f"{dict_h}\nstream\n".encode("ascii") + stream + b"\nendstream"))
        parts = ["q"]
        for i, im in enumerate(page_imgs):
            dpi = float(im.get("dpi") or 600)
            def px_to_pt(v, dpi=dpi):
                return v * 72.0 / dpi
            x_pt = px_to_pt(im["x_px"])
            y_pt = page_h_pt - px_to_pt(im["y_px"] + im["h"])
            parts.append(f"q {px_to_pt(im['w']):.5f} 0 0 {px_to_pt(im['h']):.5f} {x_pt:.5f} {y_pt:.5f} cm /Im{i} Do Q")
        parts.append("Q")
        content_c = flate(("\n".join(parts) + "\n").encode("ascii"))
        contents_id = add(
            f"<< /Length {len(content_c)} /Filter /FlateDecode >>\nstream\n".encode("ascii") + content_c + b"\nendstream"
        )
        xobj = " ".join(f"/Im{i} {img_ids[i]} 0 R" for i in range(len(page_imgs)))
        page_ids.append(add(
            (f"<< /Type /Page /Parent {pages_id} 0 R "
             f"/MediaBox [ 0 0 {page_w_pt:.6f} {page_h_pt:.6f} ] "
             f"/Resources << /XObject << {xobj} >> >> "
             f"/Contents {contents_id} 0 R "
             f"/ViewerPreferences << /PrintScaling /None >> >>").encode("ascii")
        ))
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R /ViewerPreferences << /PrintScaling /None >> >>".encode("ascii")
    objs[pages_id - 1] = f"<< /Type /Pages /Kids [ {kids} ] /Count {len(page_ids)} >>".encode("ascii")
    buf = io.BytesIO()
    buf.write(b"%PDF-1.3\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for i, obj in enumerate(objs, start=1):
        offsets.append(buf.tell())
        buf.write(f"{i} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")
    xref = buf.tell()
    buf.write(f"xref\n0 {len(objs)+1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(f"trailer << /Size {len(objs)+1} /Root {catalog_id} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue())
