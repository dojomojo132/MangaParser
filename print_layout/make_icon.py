"""Иконка панели «Манга → печать»: тёмная плитка, открытая манга с раскадровкой, выходящая из оранжевого принтера.
python make_icon.py <out_dir>  ->  icon.ico (16..256), icon.png (256), icon-32.png"""
import io, struct, sys
from pathlib import Path
from PIL import Image, ImageDraw

BG, EDGE, PAPER, INK, ORANGE, ORANGE2 = "#1a1d23", "#3a404c", "#eef0f3", "#1a1d23", "#f0a43a", "#ffbe5c"
SIZES = [16, 24, 32, 48, 64, 128, 256]


def draw(size: int) -> Image.Image:
    ss = 4 if size >= 32 else 8
    W = size * ss
    k = W / 256.0
    im = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    P = lambda *xy: [round(v * k) for v in xy]  # noqa: E731
    small = size <= 24
    # плитка
    d.rounded_rectangle(P(6, 6, 250, 250), radius=round(56 * k), fill=BG,
                        outline=EDGE if size >= 48 else None, width=max(1, round(5 * k)))
    if small:
        # 16/24: один лист с крупной раскадровкой (2 панели + оранжевая) и принтер-полоса
        d.rectangle(P(44, 30, 212, 176), fill=PAPER)
        lw = 22
        d.rectangle(P(44 + 0, 103 - lw // 2, 212, 103 + lw // 2), fill=INK)        # горизонталь
        d.rectangle(P(128 - lw // 2, 30, 128 + lw // 2, 103), fill=INK)              # вертикаль сверху
        d.rectangle(P(140, 30 + 0, 212, 92), fill=ORANGE2)                            # акцент-панель
        d.rounded_rectangle(P(22, 150, 234, 232), radius=round(22 * k), fill=ORANGE)  # принтер
        d.rectangle(P(52, 168, 204, 186), fill=INK)                                    # щель
        return im.resize((size, size), Image.LANCZOS)
    lw = max(6, 256 / size * 1.3)
    # открытая книга: две страницы с раскадровкой, корешок по центру
    left = [(30, 58), (122, 50), (124, 182), (30, 182)]
    right = [(134, 50), (226, 58), (226, 182), (132, 182)]
    d.polygon([tuple(P(*p)) for p in left], fill=PAPER)
    d.polygon([tuple(P(*p)) for p in right], fill=PAPER)
    d.line(P(128, 48, 128, 184), fill=INK, width=round(lw * 1.2 * k))
    m = 12  # поле страницы
    # левая: широкая сверху, две снизу
    d.rectangle(P(30 + m, 70, 122 - m, 112), outline=INK, width=round(lw * k))
    d.rectangle(P(30 + m, 120, 72, 170), outline=INK, width=round(lw * k))
    d.rectangle(P(80, 120, 122 - m, 170), outline=INK, width=round(lw * k), fill=ORANGE2)
    # правая: две сверху, высокая снизу; «речевой пузырь»
    d.rectangle(P(134 + m, 68, 176, 110), outline=INK, width=round(lw * k))
    d.rectangle(P(184, 68, 226 - m, 110), outline=INK, width=round(lw * k))
    d.rectangle(P(134 + m, 118, 226 - m, 170), outline=INK, width=round(lw * k))
    if size >= 48:
        d.ellipse(P(150, 126, 186, 150), outline=INK, width=max(1, round(lw * 0.8 * k)))
        d.polygon([tuple(P(*p)) for p in [(160, 148), (156, 160), (170, 149)]], fill=INK)
    # принтер: книга «выходит» из него
    d.rounded_rectangle(P(18, 160, 238, 232), radius=round(20 * k), fill=ORANGE)
    d.rectangle(P(40, 174, 216, 186), fill=INK)  # щель подачи
    if size >= 32:
        d.ellipse(P(198, 202, 214, 218), fill=INK)  # индикатор
        d.rounded_rectangle(P(40, 204, 120, 214), radius=round(4 * k), fill="#c9852b")
    return im.resize((size, size), Image.LANCZOS)


def write_ico(path: Path, images: list[Image.Image]) -> None:
    """ICO с PNG-кадрами (каждый размер нарисован отдельно, а не уменьшен из 256)."""
    blobs = []
    for im in images:
        b = io.BytesIO(); im.save(b, "PNG"); blobs.append(b.getvalue())
    head = struct.pack("<HHH", 0, 1, len(images))
    off = 6 + 16 * len(images)
    ent = b""
    for im, data in zip(images, blobs):
        w, h = im.size
        ent += struct.pack("<BBBBHHII", w % 256, h % 256, 0, 0, 1, 32, len(data), off)
        off += len(data)
    path.write_bytes(head + ent + b"".join(blobs))


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    out.mkdir(parents=True, exist_ok=True)
    imgs = [draw(s) for s in SIZES]
    write_ico(out / "icon.ico", imgs)
    imgs[-1].save(out / "icon.png")
    imgs[2].save(out / "icon-32.png")
    print("ok", [im.size for im in imgs])
