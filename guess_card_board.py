"""Render guess history and card artwork clues for OneBot."""

from __future__ import annotations

from io import BytesIO
from math import ceil
import os
from pathlib import Path
from random import Random

from .guess_card import GuessArtHint, GuessBoard


COLUMN_WIDTHS = {
    "猜测": 186, "类型": 79, "子类": 122, "属性": 65, "种族": 105,
    "星/阶/LINK": 133, "等级": 80, "阶级": 80, "LINK值": 104,
    "ATK": 90, "DEF": 90, "字段": 136, "灵摆": 75, "效果标签": 280,
}
LEGEND = "✓ 相同   × 不同   ≈ 部分相同   ↑/↓ 谜底数值较高/较低"
CELL_COLORS = {
    "✓": ("#d3f3e3", "#14563e"),
    "×": ("#f9e2e1", "#7f3030"),
    "≈": ("#ffedbf", "#704b0c"),
    "↑": ("#e2eafa", "#244c82"),
    "↓": ("#e2eafa", "#244c82"),
}


def _font_paths(font_dirs: tuple[Path, ...]):
    for directory in font_dirs:
        if directory.is_dir():
            for path in sorted(directory.iterdir()):
                if path.suffix.lower() in {".ttf", ".ttc", ".otf"}:
                    yield path
    windows_fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    yield from (windows_fonts / name for name in ("msyh.ttc", "simhei.ttf", "simsun.ttc"))
    yield from map(Path, (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    ))


def _load_fonts(font_dirs: tuple[Path, ...], image_font):
    for path in _font_paths(font_dirs):
        try:
            body = image_font.truetype(str(path), 22)
            if bytes(body.getmask("猜")) == bytes(body.getmask("\u0378")):
                continue
            return body, image_font.truetype(str(path), 30)
        except (OSError, ValueError):
            continue
    return None


def _wrap(text: str, width: int, draw, font) -> list[str]:
    lines = []
    line = ""
    for character in text:
        if line and draw.textlength(line + character, font=font) > width:
            lines.append(line)
            line = ""
        line += character
    return lines + [line]


def render_guess_board(board: GuessBoard, font_dirs: tuple[Path, ...]) -> bytes | None:
    from PIL import Image, ImageDraw, ImageFont

    fonts = _load_fonts(font_dirs, ImageFont)
    if fonts is None:
        return None
    body_font, title_font = fonts
    padding, cell_padding, gap = 22, 8, 3
    layout = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    widths = [max(COLUMN_WIDTHS[column], ceil(layout.textlength(column, font=body_font)) + 2 * cell_padding + gap)
              for column in board.columns]
    widths[0] += max(0, 550 - sum(widths))
    width = sum(widths) + 2 * padding
    line_height = 30
    row_lines = [
        [_wrap(cell.value + cell.comparison.replace("✓", "="), cell_width - 2 * cell_padding - gap, layout, body_font)
         for cell, cell_width in zip(row, widths)]
        for row in board.rows
    ]
    heights = [max(map(len, row)) * line_height + 2 * cell_padding for row in row_lines]
    header_height = 47
    body_height = sum(heights) if heights else 51
    canvas = Image.new("RGB", (width, padding + 52 + header_height + body_height + 40 + padding), "#f3f6fb")
    draw = ImageDraw.Draw(canvas)
    draw.text((padding, padding), board.title, fill="#182844", font=title_font)

    x, y = padding, padding + 52
    for column, cell_width in zip(board.columns, widths):
        draw.rounded_rectangle((x, y, x + cell_width - gap, y + header_height - gap), 5, fill="#223958")
        draw.text((x + cell_padding, y + 6), column, fill="#ffffff", font=body_font)
        x += cell_width
    y += header_height

    for row, wrapped, height in zip(board.rows, row_lines, heights):
        x = padding
        for cell, lines, cell_width in zip(row, wrapped, widths):
            background, foreground = CELL_COLORS.get(cell.comparison, ("#e8eef7", "#233a55"))
            draw.rounded_rectangle((x, y, x + cell_width - gap, y + height - gap), 5, fill=background)
            y_text = y + cell_padding
            for line in lines:
                draw.text((x + cell_padding, y_text), line, fill=foreground, font=body_font)
                y_text += line_height
            x += cell_width
        y += height

    if board.rows:
        draw.text((padding, y + 9), LEGEND.replace("✓", "="), fill="#43536a", font=body_font)
    else:
        draw.text((padding + cell_padding, y + 10), "等待第一条猜测", fill="#43536a", font=body_font)

    with BytesIO() as output:
        canvas.save(output, format="PNG")
        return output.getvalue()


def render_guess_art(data: bytes, hint: GuessArtHint) -> bytes | None:
    from PIL import Image

    # The CDN artwork variants omit the card frame, name and passcode.
    expected_size = (290, 216) if hint.pendulum else (256, 256)
    with Image.open(BytesIO(data)) as artwork:
        if artwork.size != expected_size:
            return None
        width, height = artwork.size
        size = min(width, height) * 3 // 5
        # Repeated requests show the same crop instead of exposing more of the illustration.
        position = Random(hint.card_id)
        left = position.randrange(width - size + 1)
        top = position.randrange(height - size + 1)
        with artwork.crop((left, top, left + size, top + size)).convert("RGB") as crop, BytesIO() as output:
            crop.info.clear()
            crop.save(output, format="PNG")
            return output.getvalue()
