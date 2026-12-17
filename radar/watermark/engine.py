"""Наложение знака ВИШ на фото: геометрия по стандарту команды и сохранение без лишних потерь.

Стандарт замерен по образцам команды: видимая часть знака занимает 17,5% короткой стороны кадра,
отступы от краёв — 8,5% ширины знака (≈1,5% короткой стороны). Считаем от короткой стороны, поэтому
у вертикального, горизонтального и вытянутого телефонного кадра знак одного размера относительно кадра.

Геометрия — чистые функции (их проверяют тесты), Pillow нужен только в render().
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from functools import cache
from pathlib import Path

ASSETS = Path(__file__).with_name("assets")

# Ключ → (подпись, файл). Файлы — прозрачные PNG, обрезанные по видимой части знака.
MARKS: dict[str, tuple[str, str]] = {
    "white": ("Белый", "vish_white.png"),
    "simple": ("Упрощённый", "vish_simple.png"),
    "color": ("Цветной", "vish_color.png"),
}
# Ширина знака в долях короткой стороны: «стандарт» — свежие серии команды, «крупный» — летняя серия.
SIZES: dict[str, tuple[str, float]] = {
    "std": ("Стандарт", 0.175),
    "big": ("Крупный", 0.206),
}
MARGIN_OF_MARK = 0.085  # отступ от краёв в долях ширины знака
# Позиции: строка t|m|b (верх, середина, низ) + столбец l|c|r (лево, центр, право).
POSITIONS = ("tl", "tc", "tr", "ml", "mc", "mr", "bl", "bc", "br")
POSITION_LABELS = {
    "tl": "левый верх",
    "tc": "сверху по центру",
    "tr": "правый верх",
    "ml": "слева по центру",
    "mc": "по центру",
    "mr": "справа по центру",
    "bl": "левый низ",
    "bc": "снизу по центру",
    "br": "правый низ",
}
# Обрезка вытянутых кадров до «камерного» формата: длинная сторона к короткой.
CROPS: dict[str, tuple[str, float | None]] = {
    "keep": ("Как есть", None),
    "34": ("3:4", 4 / 3),
    "23": ("2:3", 3 / 2),
}
TALL_RATIO = 1.6  # длиннее 16:10 — кадр «вытянутый», бот предлагает обрезку
SHIFT_STEP = 50

JPEG_QUALITY = 95
SEND_LIMIT = 49 * 1024 * 1024  # Telegram Bot API: отправка файлов до 50 МБ
MAX_PIXELS = 80_000_000  # больше 80 Мп не открываем: защита от «бомб» и от нехватки памяти на сервере
PREVIEW_SIDE = 1280


@dataclass
class WmOptions:
    mark: str = "white"
    pos: str = "br"
    size: str = "std"
    # Обрезка и её сдвиг (−100 — к началу кадра: верх или лево, +100 — к концу) — свои у каждого фото.
    crop: str = "keep"
    shift: int = 0

    BASE_FIELDS = ("mark", "pos", "size")

    def normalized(self) -> WmOptions:
        return WmOptions(
            mark=self.mark if self.mark in MARKS else "white",
            pos=self.pos if self.pos in POSITIONS else "br",
            size=self.size if self.size in SIZES else "std",
            crop=self.crop if self.crop in CROPS else "keep",
            shift=max(-100, min(100, int(self.shift))),
        )

    def base_dict(self) -> dict[str, str]:
        return {k: v for k, v in asdict(self).items() if k in self.BASE_FIELDS}

    def with_base(self, base: WmOptions) -> WmOptions:
        """Знак, место и размер — из base, обрезка — своя."""
        return replace(self, **base.base_dict())

    def summary(self) -> str:
        return f"{MARKS[self.mark][0]}, {POSITION_LABELS[self.pos]}, {SIZES[self.size][0].lower()}"


def base_to_json(opts: WmOptions) -> str:
    return json.dumps(opts.base_dict(), ensure_ascii=False, sort_keys=True)


def base_from_json(raw: str | None) -> WmOptions:
    if not raw:
        return WmOptions()
    try:
        data = json.loads(raw)
    except ValueError:
        return WmOptions()
    if not isinstance(data, dict):
        return WmOptions()
    clean = {k: str(data[k]) for k in WmOptions.BASE_FIELDS if k in data}
    return WmOptions(**clean).normalized()


# ------------------------------------------------------------------ геометрия
def aspect(width: int, height: int) -> float:
    return max(width, height) / max(1, min(width, height))


def is_tall(width: int, height: int) -> bool:
    return aspect(width, height) > TALL_RATIO + 1e-9


def ratio_label(width: int, height: int) -> str:
    """9:19,5 / 3:4 / 16:9 — короткая сторона приводится к 9 или к ближайшему «красивому» формату."""
    known = {(3, 4): 4 / 3, (2, 3): 3 / 2, (9, 16): 16 / 9, (1, 1): 1.0, (4, 5): 5 / 4, (10, 16): 1.6}
    r = aspect(width, height)
    for (a, b), value in known.items():
        if abs(r - value) < 0.02:
            pair = (a, b) if width <= height else (b, a)
            return f"{pair[0]}:{pair[1]}"
    long = f"{r * 9:.1f}".replace(".0", "").replace(".", ",")
    return f"9:{long}" if width <= height else f"{long}:9"


def crop_box(width: int, height: int, crop: str, shift: int = 0) -> tuple[int, int, int, int]:
    """Рамка обрезки (left, top, right, bottom). Режется только длинная сторона; shift двигает рамку."""
    target = CROPS.get(crop, CROPS["keep"])[1]
    if target is None or aspect(width, height) <= target + 1e-9:
        return 0, 0, width, height
    frac = (max(-100, min(100, shift)) + 100) / 200
    if height >= width:
        new_h = round(width * target)
        top = round((height - new_h) * frac)
        return 0, top, width, top + new_h
    new_w = round(height * target)
    left = round((width - new_w) * frac)
    return left, 0, left + new_w, height


@dataclass(frozen=True)
class Placement:
    x: int
    y: int
    width: int
    height: int
    margin: int


def placement(width: int, height: int, mark_size: tuple[int, int], opts: WmOptions) -> Placement:
    """Где и каким размером встанет видимая часть знака на кадре width×height (уже обрезанном)."""
    short = min(width, height)
    w = max(1, round(short * SIZES[opts.size][1]))
    h = max(1, round(w * mark_size[1] / mark_size[0]))
    m = round(w * MARGIN_OF_MARK)
    row, col = opts.pos[0], opts.pos[1]
    x = {"l": m, "c": (width - w) // 2, "r": width - w - m}[col]
    y = {"t": m, "m": (height - h) // 2, "b": height - h - m}[row]
    return Placement(x, y, w, h, m)


# ------------------------------------------------------------------ Pillow
class WatermarkError(Exception):
    """Понятная пользователю причина, почему фото не обработать."""


@dataclass(frozen=True)
class PhotoInfo:
    width: int  # с учётом поворота по EXIF
    height: int
    fmt: str


@dataclass(frozen=True)
class RenderResult:
    path: Path
    width: int
    height: int
    placement: Placement


def _pil():
    try:
        from PIL import Image
    except ImportError as exc:  # pip на сервере не доставил пакет — см. radar/utils/deps.py
        raise WatermarkError("На сервере не установлена библиотека Pillow, перезапустите бота") from exc

    try:  # HEIC/HEIF с айфонов — если установлен pillow-heif
        import pillow_heif

        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    return Image


@cache
def _mark(key: str):
    Image = _pil()
    with Image.open(ASSETS / MARKS[key][1]) as im:
        return im.convert("RGBA")


def mark_size(key: str) -> tuple[int, int]:
    return _mark(key).size


def _open(src: Path, *, load: bool = True):
    Image = _pil()
    try:
        im = Image.open(src)
        if im.width * im.height > MAX_PIXELS:  # Pillow сам ругается только с двойного лимита
            im.close()
            raise Image.DecompressionBombError("too many pixels")
        if load:
            im.load()
    except Image.DecompressionBombError as exc:
        raise WatermarkError("Фото слишком большое (больше 80 мегапикселей)") from exc
    except (OSError, SyntaxError, ValueError) as exc:
        raise WatermarkError("Не получилось открыть файл как картинку") from exc
    return im


def probe(src: Path) -> PhotoInfo:
    im = _open(src, load=False)
    try:
        fmt = im.format or ""
        width, height = im.size
        if im.getexif().get(0x0112, 1) in (5, 6, 7, 8):  # повёрнут на 90°: стороны меняются местами
            width, height = height, width
    finally:
        im.close()
    return PhotoInfo(width, height, fmt)


def render(src: Path, out: Path, opts: WmOptions, *, preview: bool = False) -> RenderResult:
    """Наложить знак на src и сохранить в out (суффикс выбирается тут: .jpg или .png).

    Пиксели вне знака не меняются (кроме обрезки, если её выбрали). JPEG сохраняется с теми же таблицами
    квантования, что у исходника (то есть с качеством камеры), иначе — с качеством 95 без прореживания цвета;
    цветовой профиль и EXIF сохраняются. PNG и фото с прозрачностью — в PNG без потерь.
    """
    from PIL import ImageOps

    Image = _pil()
    opts = opts.normalized()
    im = _open(src)
    icc = im.info.get("icc_profile")
    exif = im.getexif()
    fmt = (im.format or "").upper()
    jpeg_tables = _jpeg_tables(im) if fmt == "JPEG" else None
    im = ImageOps.exif_transpose(im)
    has_alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
    if im.mode == "CMYK":
        icc = None  # профиль CMYK к RGB-картинке не подходит
    im = im.convert("RGBA" if has_alpha else "RGB")

    box = crop_box(im.width, im.height, opts.crop, opts.shift)
    if box != (0, 0, im.width, im.height):
        im = im.crop(box)

    mark = _mark(opts.mark)
    place = placement(im.width, im.height, mark.size, opts)
    scaled = mark.resize((place.width, place.height), Image.Resampling.LANCZOS)
    if has_alpha:
        im.alpha_composite(scaled, (place.x, place.y))
    else:
        im.paste(scaled.convert("RGB"), (place.x, place.y), scaled.getchannel("A"))

    if preview:
        im.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE), Image.Resampling.LANCZOS)
        path = out.with_suffix(".jpg")
        im.convert("RGB").save(path, "JPEG", quality=85)
        return RenderResult(path, im.width, im.height, place)

    exif[0x0112] = 1  # поворот уже применён
    exif_bytes = exif.tobytes()
    extra = {"icc_profile": icc} if icc else {}
    path = out.with_suffix(".png" if has_alpha or fmt == "PNG" else ".jpg")
    if path.suffix == ".png":
        im.save(path, "PNG", exif=exif_bytes, compress_level=6, **extra)
        if path.stat().st_size <= SEND_LIMIT:
            return RenderResult(path, im.width, im.height, place)
        path.unlink(missing_ok=True)
        path = out.with_suffix(".jpg")
        if has_alpha:
            im = _flatten(im)
    attempts: list[dict] = [jpeg_tables] if jpeg_tables else []
    attempts += [{"quality": q, "subsampling": 0} for q in (JPEG_QUALITY, 90, 85)]
    for params in attempts:
        im.save(path, "JPEG", exif=exif_bytes, **params, **extra)
        if path.stat().st_size <= SEND_LIMIT:
            break
    else:
        path.unlink(missing_ok=True)
        raise WatermarkError("Готовое фото не помещается в 50 МБ даже после сжатия")
    return RenderResult(path, im.width, im.height, place)


def _jpeg_tables(im) -> dict | None:
    """Таблицы квантования и прореживание исходного JPEG: сохраняем с тем же качеством, что у камеры."""
    from PIL import JpegImagePlugin

    tables = getattr(im, "quantization", None)
    if not tables:
        return None
    sampling = JpegImagePlugin.get_sampling(im)
    return {"qtables": tables, "subsampling": sampling if sampling >= 0 else 0}


def _flatten(im):
    Image = _pil()
    bg = Image.new("RGB", im.size, (255, 255, 255))
    bg.paste(im, mask=im.getchannel("A"))
    return bg
