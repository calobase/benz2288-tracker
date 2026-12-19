"""報價表解析：依格線找出欄與列，讀「區段標題 / 容量 / 顏色字 / 價格」。

店家常重排顏色分組、調整欄寬，所以欄位一律從格線推算，不寫死座標。
"""

import json
import platform
import re
from pathlib import Path

import numpy as np
import pytesseract
from PIL import Image, ImageFilter

if platform.system() == "Windows":
    pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

COLORS = ["紅", "銀", "黑", "藍"]
SECTION_MODELS = [            # 先比對較長的名稱
    (re.compile(r"18\s*PRO\s*MAX"), "iPhone 18 Pro Max"),
    (re.compile(r"18\s*PRO"),       "iPhone 18 Pro"),
]
SECTIONS = ["iPhone 18 Pro", "iPhone 18 Pro Max"]
MODEL_NAMES = [f"{s} 256G {c}" for s in SECTIONS for c in COLORS]
PRICE_RANGE = (20000, 150000)

TITLE_X = (5, 265)        # 區段標題欄內側，只用來找橫貫標題欄的分隔線
CAP_OFFSET = (55, 122)    # 容量文字相對於標籤欄左框線的位置，其右為顏色字
MIN_SCORE, MIN_MARGIN = 0.78, 0.08

COLOR_GLYPHS_JSON = Path(__file__).parent / "color_glyphs.json"


def _groups(idx, gap: int = 1) -> list:
    """把遞增整數序列切成區段 [(start, end_inclusive), ...]，間隔 <= gap 視為相連"""
    out = []
    for i in idx:
        if out and i - out[-1][1] <= gap:
            out[-1][1] = int(i)
        else:
            out.append([int(i), int(i)])
    return [tuple(g) for g in out]


def _load_glyphs() -> dict:
    raw = json.loads(COLOR_GLYPHS_JSON.read_text(encoding="utf-8"))
    return {k: [np.array([[c == "#" for c in row] for row in g]) for g in glyphs]
            for k, glyphs in raw.items()}


def _canvas(glyph, dy: int = 0, dx: int = 0):
    """置中放到固定畫布並輕微模糊、正規化，讓 1px 的渲染差異不影響比對"""
    c = np.zeros((28, 28))
    h, w = min(glyph.shape[0], 24), min(glyph.shape[1], 24)
    y, x = (28 - h) // 2 + dy, (28 - w) // 2 + dx
    c[y:y + h, x:x + w] = glyph[:h, :w]
    p = np.pad(c, 1)
    for axis in (0, 1):
        p = np.roll(p, 1, axis) + 4 * p + np.roll(p, -1, axis)
    c = p[1:-1, 1:-1]
    c = c - c.mean()
    return c / np.linalg.norm(c)


def _classify_color(glyph, templates) -> tuple:
    """回傳 (顏色或 None, 最佳顏色, 分數)"""
    shifts = [_canvas(glyph, dy, dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1)]
    scores = sorted(((max(float((s * _canvas(t)).sum()) for t in variants for s in shifts), name)
                     for name, variants in templates.items()), reverse=True)
    (s1, name), (s2, _) = scores[:2]
    return (name if s1 >= MIN_SCORE and s1 - s2 >= MIN_MARGIN else None), name, s1


def _color_glyphs(mask) -> list:
    """切出標籤中的每個顏色字，略過「/」等窄符號"""
    out = []
    for c1, c2 in _groups(np.where(mask.any(axis=0))[0], gap=3):
        if c2 - c1 + 1 < 13:
            continue
        g = mask[:, c1:c2 + 1]
        ys = np.where(g.any(axis=1))[0]
        out.append(g[ys[0]:ys[-1] + 1])
    return out


def _read_price(binary: Image.Image) -> int | None:
    text = pytesseract.image_to_string(
        binary, config="--psm 7 -c tessedit_char_whitelist=$0123456789,")
    m = re.search(r"(\d[\d,]{3,})", text)
    v = int(m.group(1).replace(",", "")) if m else 0
    return v if PRICE_RANGE[0] <= v <= PRICE_RANGE[1] else None


def _ocr_price(img: Image.Image, box: tuple) -> int | None:
    """多組參數投票。紅字直接依顏色取字；灰字（缺貨）與背景同色盤，靠模糊後的明暗差"""
    crop = img.crop(box)
    size = (crop.width * 4, crop.height * 4)
    ink = np.asarray(crop).min(axis=2) < 130
    votes = []
    if ink.sum() >= 100:
        mask = Image.fromarray(np.where(ink, 0, 255).astype("uint8")).resize(size, Image.BICUBIC)
        for blur in (1, 2, 3):
            b = mask.filter(ImageFilter.GaussianBlur(blur)).point(lambda p: 0 if p < 150 else 255)
            votes.append(_read_price(b))
    else:
        gray = crop.convert("L").resize(size, Image.BICUBIC)
        for blur, off in ((4, 6), (4, 10), (3, 10)):
            a = np.asarray(gray.filter(ImageFilter.GaussianBlur(blur)), dtype=float)
            votes.append(_read_price(Image.fromarray(
                np.where(a < np.median(a) - off, 0, 255).astype("uint8"))))
    votes = [v for v in votes if v]
    return max(set(votes), key=votes.count) if votes else None


def _ocr_text(img: Image.Image, box: tuple, whitelist: str, psm: int) -> str:
    a = np.asarray(img.crop(box)).astype(int)
    b = Image.fromarray(np.where(a.min(axis=2) < 180, 0, 255).astype("uint8"))
    b = b.resize((b.width * 3, b.height * 3), Image.LANCZOS)
    return pytesseract.image_to_string(
        b, config=f"--psm {psm} -c tessedit_char_whitelist={whitelist}").upper()


def parse_price_table(img: Image.Image) -> list:
    """回傳每一列 {section, capacity, colors, unknown, price, box}"""
    a = np.asarray(img).astype(int)
    dark = a.sum(axis=2) < 200
    not_bg = a.min(axis=2) < 200
    blue = (a[:, :, 0] <= 160) & (a[:, :, 2] >= 200)
    templates = _load_glyphs()

    tx1, tx2 = TITLE_X
    sec_lines = _groups(np.where(dark[:, tx1:tx2].mean(axis=1) >= 0.95)[0])
    rows = []
    for (_, top), (bottom, _) in zip(sec_lines, sec_lines[1:]):
        if bottom - top < 20:
            continue
        title = _ocr_text(img, (tx1, top + 1, tx2, bottom),
                          "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ", 6)
        section = next((name for pat, name in SECTION_MODELS if pat.search(title)), None)
        if not section:
            continue

        # 前三條直線依序是：標籤欄左框、標籤欄右框（= 現金價左框）、現金價右框
        v = _groups(np.where(not_bg[top + 2:bottom - 1, tx2:].mean(axis=0) >= 0.85)[0] + tx2, gap=2)
        if len(v) < 3:
            print(f"   ⚠️  {section} 找不到欄位框線")
            continue
        label_l, label_r, price_r = v[0][1], v[1][0], v[2][0]
        price_l = v[1][1]

        seg = not_bg[top:bottom + 1, label_l + 5:label_r - 5]
        row_lines = _groups(top + np.where(seg.mean(axis=1) >= 0.85)[0])
        for (_, y1), (y2, _) in zip(row_lines, row_lines[1:]):
            if y2 - y1 < 15:
                continue
            cap = _ocr_text(img, (label_l + CAP_OFFSET[0], y1 + 2, label_l + CAP_OFFSET[1], y2 - 1),
                            "0123456789GTB", 7).strip()
            price = _ocr_price(img, (price_l + 4, y1 + 2, price_r - 3, y2 - 1))
            if not cap and price is None:
                continue                       # 空白分隔列
            colors, unknown = [], 0
            for g in _color_glyphs(blue[y1 + 2:y2 - 1, label_l + CAP_OFFSET[1]:label_r - 2]):
                color, guess, score = _classify_color(g, templates)
                if color:
                    colors.append(color)
                else:
                    unknown += 1
                    print(f"   ⚠️  y={y1} 無法辨識的顏色字（最佳 {guess} {score:.2f}）")
            rows.append({"section": section, "capacity": cap, "colors": colors,
                         "unknown": unknown, "price": price, "box": (label_l, y1, price_r, y2)})
    return rows


def extract_prices(rows: list) -> dict:
    """依列標籤對應到追蹤機型；標籤完全沒寫顏色才代表四色同價"""
    prices = {n: None for n in MODEL_NAMES}
    for r in rows:
        if "256" not in r["capacity"] or r["price"] is None:
            continue
        colors = r["colors"]
        if not colors and not r["unknown"]:
            colors = COLORS
        for c in colors:
            name = f"{r['section']} 256G {c}"
            if prices[name] is None:
                prices[name] = r["price"]
    return prices


def unread_sections(prices: dict) -> list:
    """整個機型一個價格都沒讀到，代表版面可能改了"""
    return [s for s in SECTIONS if not any(prices[f"{s} 256G {c}"] for c in COLORS)]
