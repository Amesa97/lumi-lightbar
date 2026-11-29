"""生成重构版 Lumi 应用图标（#2A2441 -> #171426 暮紫渐变底块 + 连续琥珀光学暖晕与柔光圆点 + 温润饱满暖白小写 i 立柱）。

用法（需要 Pillow）：python scripts/make_icons.py
输出：
  lightbar_proximity/ui/app_icon.png   1024x1024，macOS 圆角图标
  assets/AppIcon.png                   1024x1024 预览图
  assets/AppIcon.icns                  打包进 Lumi.app
"""

from __future__ import annotations

import math
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent


def render(size: int, padding_ratio: float = 100 / 1024) -> Image.Image:
    # 在固定超采样画布上执行高精度光学合成，保证所有导出尺寸光晕平滑统一
    work = 1024 if size <= 512 else size * 2
    pad = work * padding_ratio
    tile = work - 2.0 * pad
    radius = tile * 0.2237

    # 1. 圆角底块蒙版
    mask = Image.new("L", (work, work), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle((pad, pad, pad + tile, pad + tile), radius=radius, fill=255)

    # 2. 深邃暮紫纵深渐变底色（#2A2441 -> #211D33 -> #171426）
    grad_1d = Image.new("RGBA", (1, work), (0, 0, 0, 0))
    for y in range(work):
        t = max(0.0, min(1.0, (y - pad) / max(1.0, tile)))
        if t < 0.48:
            k = t / 0.48
            r = int(round(42 * (1.0 - k) + 33 * k))
            g = int(round(36 * (1.0 - k) + 29 * k))
            b = int(round(65 * (1.0 - k) + 51 * k))
        else:
            k = (t - 0.48) / 0.52
            r = int(round(33 * (1.0 - k) + 23 * k))
            g = int(round(29 * (1.0 - k) + 20 * k))
            b = int(round(51 * (1.0 - k) + 38 * k))
        grad_1d.putpixel((0, y), (r, g, b, 255))
    bg = grad_1d.resize((work, work), Image.BILINEAR)
    bg.putalpha(mask)

    # 3. 连续高斯琥珀光学暖晕（无硬边阶梯圆环、无空心靶环）
    cx = pad + 0.50 * tile
    cy = pad + 0.312 * tile

    aura_outer = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    ad1 = ImageDraw.Draw(aura_outer)
    r_a1 = 0.272 * tile
    ad1.ellipse((cx - r_a1, cy - r_a1, cx + r_a1, cy + r_a1), fill=(255, 172, 32, 148))
    aura_outer = aura_outer.filter(ImageFilter.GaussianBlur(radius=0.115 * tile))

    aura_inner = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    ad2 = ImageDraw.Draw(aura_inner)
    r_a2 = 0.172 * tile
    ad2.ellipse((cx - r_a2, cy - r_a2, cx + r_a2, cy + r_a2), fill=(255, 200, 74, 178))
    aura_inner = aura_inner.filter(ImageFilter.GaussianBlur(radius=0.050 * tile))

    down_wash = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    dwd = ImageDraw.Draw(down_wash)
    wx = 0.20 * tile
    wy = 0.155 * tile
    wcy = cy + 0.08 * tile
    dwd.ellipse((cx - wx, wcy - wy, cx + wx, wcy + wy), fill=(255, 186, 56, 56))
    down_wash = down_wash.filter(ImageFilter.GaussianBlur(radius=0.065 * tile))

    halo = Image.alpha_composite(aura_outer, aura_inner)
    halo = Image.alpha_composite(halo, down_wash)
    halo.putalpha(ImageChops.multiply(halo.getchannel("A"), mask))
    img = Image.alpha_composite(bg, halo)

    # 4. 温暖柔和发光琥珀圆点（温润内发光，避免生硬白斑：#FFE79E -> #FFB626 -> #E5870A）
    orb_r = 0.114 * tile
    orb_box_pad = int(math.ceil(orb_r + 4))
    orb_dim = orb_box_pad * 2
    orb_layer = Image.new("RGBA", (orb_dim, orb_dim), (0, 0, 0, 0))
    orb_px = orb_layer.load()
    hx, hy = orb_box_pad - 0.14 * orb_r, orb_box_pad - 0.20 * orb_r
    for py in range(orb_dim):
        for px in range(orb_dim):
            dx = px + 0.5 - orb_box_pad
            dy = py + 0.5 - orb_box_pad
            dist = math.hypot(dx, dy)
            if dist <= orb_r + 1.0:
                cov = max(0.0, min(1.0, orb_r + 0.5 - dist))
                hd = min(1.0, math.hypot(px + 0.5 - hx, py + 0.5 - hy) / (1.68 * orb_r))
                u = hd * hd * (3.0 - 2.0 * hd)
                if u < 0.50:
                    k = u / 0.50
                    rr = int(round(255 * (1.0 - k) + 255 * k))
                    gg = int(round(231 * (1.0 - k) + 182 * k))
                    bb = int(round(158 * (1.0 - k) + 38 * k))
                else:
                    k = (u - 0.50) / 0.50
                    rr = int(round(255 * (1.0 - k) + 229 * k))
                    gg = int(round(182 * (1.0 - k) + 135 * k))
                    bb = int(round(38 * (1.0 - k) + 10 * k))
                orb_px[px, py] = (rr, gg, bb, int(round(255 * cov)))
    ox = int(round(cx - orb_box_pad))
    oy = int(round(cy - orb_box_pad))
    orb_canvas = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    orb_canvas.paste(orb_layer, (ox, oy))
    img = Image.alpha_composite(img, orb_canvas)

    # 5. 回归圆润饱满的暖白雕塑感小写 i 胶囊立柱（half_w=0.146 略厚于圆点半径，亲和稳重）
    half_w = 0.146 * tile
    y0 = pad + 0.486 * tile
    y1 = pad + 0.852 * tile

    # 底层轻微投影，拉开立柱与暮紫底块的实体立体层次
    shadow_layer = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    sh_draw = ImageDraw.Draw(shadow_layer)
    sh_off = 0.016 * tile
    sh_draw.rounded_rectangle(
        (cx - half_w, y0 + sh_off, cx + half_w, y1 + sh_off),
        radius=half_w,
        fill=(12, 9, 22, 85),
    )
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=0.024 * tile))
    shadow_layer.putalpha(ImageChops.multiply(shadow_layer.getchannel("A"), mask))
    img = Image.alpha_composite(img, shadow_layer)

    stem_mask = Image.new("L", (work, work), 0)
    sd = ImageDraw.Draw(stem_mask)
    sd.rounded_rectangle((cx - half_w, y0, cx + half_w, y1), radius=half_w, fill=255)

    # 顶部受上方暖晕漫反射浸润 (#FFF6DE -> #F7F2E8 -> #E2D9C7)
    stem_grad_1d = Image.new("RGBA", (1, work), (247, 242, 232, 255))
    for y in range(int(y0) - 2, int(y1) + 3):
        if 0 <= y < work:
            t = max(0.0, min(1.0, (y - y0) / max(1.0, y1 - y0)))
            if t < 0.22:
                k = t / 0.22
                r = int(round(255 * (1.0 - k) + 247 * k))
                g = int(round(246 * (1.0 - k) + 242 * k))
                b = int(round(222 * (1.0 - k) + 232 * k))
            elif t < 0.65:
                stem_grad_1d.putpixel((0, y), (247, 242, 232, 255))
                continue
            else:
                k = (t - 0.65) / 0.35
                r = int(round(247 * (1.0 - k) + 226 * k))
                g = int(round(242 * (1.0 - k) + 217 * k))
                b = int(round(232 * (1.0 - k) + 199 * k))
            stem_grad_1d.putpixel((0, y), (r, g, b, 255))
    stem_fill = stem_grad_1d.resize((work, work), Image.BILINEAR)
    stem_fill.putalpha(stem_mask)
    img = Image.alpha_composite(img, stem_fill)

    # 6. 细腻内缘玻璃高光描边
    rim = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rim)
    stroke_w = max(2, int(round(work * 0.0028)))
    rd.rounded_rectangle(
        (pad + stroke_w / 2, pad + stroke_w / 2, pad + tile - stroke_w / 2, pad + tile - stroke_w / 2),
        radius=radius - stroke_w / 2,
        outline=(255, 246, 228, 38),
        width=stroke_w,
    )
    img = Image.alpha_composite(img, rim)

    if size == work:
        return img
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    ui_dir = ROOT / "lightbar_proximity" / "ui"
    ui_dir.mkdir(parents=True, exist_ok=True)
    icon_1024 = render(1024)
    icon_1024.save(ui_dir / "app_icon.png")

    assets = ROOT / "assets"
    assets.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "AppIcon.iconset"
        iconset.mkdir()
        for base in (16, 32, 128, 256, 512):
            icon_1024.resize((base, base), Image.LANCZOS).save(iconset / f"icon_{base}x{base}.png")
            icon_1024.resize((base * 2, base * 2), Image.LANCZOS).save(
                iconset / f"icon_{base}x{base}@2x.png"
            )
        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset), "-o", str(assets / "AppIcon.icns")],
            check=True,
        )
    shutil.copy(ui_dir / "app_icon.png", assets / "AppIcon.png")
    print("ok:", ui_dir / "app_icon.png", assets / "AppIcon.icns")


if __name__ == "__main__":
    main()
