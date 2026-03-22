#!/usr/bin/env python3
"""
Convert Steam Spring 2026 SVG cursors to Windows .cur files.

Usage:
    pip install pillow
    python make_cursors.py

Outputs a 'cursors/' folder with:
    normal.cur   - frame 01 (open eye, default)
    idle.cur     - frame 03 (shifted eye, alternates with normal when cursor is still)
    click.cur    - frame 02 (closed eye, on mouse down)
    loading.cur  - frame 04 (loading/busy)

Then double-click cursors/install_cursors.reg to apply normal + loading.
Use click_cursor.ahk for the on-click and idle animations (requires AutoHotkey v2).
"""

import os
import re
import struct
import io
import sys
import xml.etree.ElementTree as ET
from PIL import Image, ImageDraw

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(SCRIPT_DIR, "cursors")

# (svg filename, hotspot_x, hotspot_y)
# These icons are circular blobs — hotspot at center (16,16 for 32px)
# Hotspot stored as (x_frac, y_frac) — fraction of the rendered image size.
# Derived by tracing the cls-3 (orange beak) path to its leftmost endpoint
# in the 500x500 viewBox, then dividing by 500.
#
#   Frame 01 beak tip: (94.82, 274.14) / 500  → normal & click (click is
#     transient so keeping it consistent with normal feels better)
#   Frame 04 beak tip: (76.51, 310.20) / 500  → loading
CURSORS = {
    "normal":  ("spring2026_01.svg", 94.82/500, 274.14/500),
    "click":   ("spring2026_02.svg", 94.82/500, 274.14/500),
    "loading": ("spring2026_04.svg", 76.51/500, 310.20/500),
}

# normal/click at standard sizes; loading slightly larger so it reads differently
CURSOR_SIZES = {
    "normal":  [32, 48],
    "click":   [32, 48],
    "loading": [48, 64],
}


# ── Pure-Pillow SVG renderer ──────────────────────────────────────────────────
# Handles the subset of SVG used by these Steam cursor files:
#   <style> CSS class fills, <path> elements, M/m/L/l/C/c/S/s/Z/z commands.

def _parse_css(style_block: str) -> dict[str, str]:
    """Return {classname: fill_value} from a <style> block."""
    result = {}
    for m in re.finditer(r'\.([\w-]+)\{([^}]*)\}', style_block):
        for prop in m.group(2).split(';'):
            prop = prop.strip()
            if prop.startswith('fill:'):
                result[m.group(1)] = prop[5:].strip()
    return result


def _parse_color(val: str) -> tuple | None:
    """Return (R,G,B,255) or None for 'none'."""
    val = val.strip()
    if val == 'none' or not val:
        return None
    if val.startswith('#'):
        h = val[1:]
        if len(h) == 3:
            h = h[0]*2 + h[1]*2 + h[2]*2
        return (int(h[0:2],16), int(h[2:4],16), int(h[4:6],16), 255)
    return (0, 0, 0, 255)


def _parse_path(d: str) -> list[tuple[str, list[float]]]:
    """Tokenise SVG path data into (cmd, [args]) pairs with implicit repetition."""
    nargs = {'M':2,'m':2,'L':2,'l':2,'H':1,'h':1,'V':1,'v':1,
             'C':6,'c':6,'S':4,'s':4,'Z':0,'z':0}
    implicit = {'M':'L', 'm':'l'}
    tokens = re.findall(
        r'[MmLlHhVvCcSsZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?', d)
    out, cmd, buf = [], None, []
    for t in tokens:
        if t in nargs:
            if cmd is not None and (buf or nargs[cmd] == 0):
                out.append((cmd, buf))
            cmd, buf = t, []
        else:
            buf.append(float(t))
            n = nargs.get(cmd, 0)
            if n and len(buf) == n:
                out.append((cmd, buf[:]))
                buf = []
                cmd = implicit.get(cmd, cmd)
    if cmd is not None and buf:
        out.append((cmd, buf))
    return out


def _flatten(commands: list, steps: int = 20) -> list[list[tuple[float,float]]]:
    """Convert path commands to filled polygon rings."""
    rings, pts = [], []
    x = y = sx = sy = 0.0
    lx2 = ly2 = None   # last cubic control point (for S/s reflection)

    def cbez(ax,ay, bx,by, cx2,cy2, dx,dy):
        for i in range(1, steps+1):
            t = i/steps; u = 1-t
            yield (u**3*ax + 3*u**2*t*bx + 3*u*t**2*cx2 + t**3*dx,
                   u**3*ay + 3*u**2*t*by + 3*u*t**2*cy2 + t**3*dy)

    for cmd, a in commands:
        if   cmd=='M': (x,y)=(a[0],a[1]); sx,sy=x,y; pts=[(x,y)]; lx2=ly2=None
        elif cmd=='m':
            if pts: rings.append(pts); pts=[]
            x+=a[0]; y+=a[1]; sx,sy=x,y; pts=[(x,y)]; lx2=ly2=None
        elif cmd=='L': x,y=a[0],a[1]; pts.append((x,y)); lx2=ly2=None
        elif cmd=='l': x+=a[0]; y+=a[1]; pts.append((x,y)); lx2=ly2=None
        elif cmd=='H': x=a[0]; pts.append((x,y)); lx2=ly2=None
        elif cmd=='h': x+=a[0]; pts.append((x,y)); lx2=ly2=None
        elif cmd=='V': y=a[0]; pts.append((x,y)); lx2=ly2=None
        elif cmd=='v': y+=a[0]; pts.append((x,y)); lx2=ly2=None
        elif cmd=='C':
            x1,y1,x2,y2,x3,y3=a
            pts.extend(cbez(x,y,x1,y1,x2,y2,x3,y3)); lx2,ly2=x2,y2; x,y=x3,y3
        elif cmd=='c':
            x1,y1=x+a[0],y+a[1]; x2,y2=x+a[2],y+a[3]; x3,y3=x+a[4],y+a[5]
            pts.extend(cbez(x,y,x1,y1,x2,y2,x3,y3)); lx2,ly2=x2,y2; x,y=x3,y3
        elif cmd=='S':
            x1=(2*x-lx2 if lx2 is not None else x); y1=(2*y-ly2 if ly2 is not None else y)
            x2,y2,x3,y3=a
            pts.extend(cbez(x,y,x1,y1,x2,y2,x3,y3)); lx2,ly2=x2,y2; x,y=x3,y3
        elif cmd=='s':
            x1=(2*x-lx2 if lx2 is not None else x); y1=(2*y-ly2 if ly2 is not None else y)
            x2,y2=x+a[0],y+a[1]; x3,y3=x+a[2],y+a[3]
            pts.extend(cbez(x,y,x1,y1,x2,y2,x3,y3)); lx2,ly2=x2,y2; x,y=x3,y3
        elif cmd in ('Z','z'):
            pts.append((sx,sy)); rings.append(pts); pts=[]; x,y=sx,sy; lx2=ly2=None

    if pts:
        rings.append(pts)
    return rings


def svg_to_png(svg_path: str, size: int) -> bytes:
    """Render an SVG to a PNG at `size`×`size` using only Pillow — no Cairo needed."""
    with open(svg_path, 'r', encoding='utf-8') as f:
        raw = f.read()

    # Parse CSS fills from <style> block
    style_m = re.search(r'<style[^>]*>(.*?)</style>', raw, re.DOTALL)
    css = _parse_css(style_m.group(1)) if style_m else {}

    # Parse SVG XML (strip XML declaration first)
    xml_str = re.sub(r'<\?xml[^?]*\?>', '', raw)
    root = ET.fromstring(xml_str)

    # Scale: viewBox is 0 0 500 500, render to `size`×`size`
    vb = root.get('viewBox', '0 0 500 500').split()
    scale = size / max(float(vb[2]), float(vb[3]))

    img = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    for elem in root.iter():
        tag = elem.tag.split('}')[-1]
        if tag != 'path':
            continue

        # Resolve fill colour
        cls = elem.get('class', '')
        fill_val = css.get(cls) or elem.get('fill', 'none')
        color = _parse_color(fill_val)
        if color is None:
            continue

        d = elem.get('d', '')
        if not d:
            continue

        for ring in _flatten(_parse_path(d)):
            if len(ring) < 3:
                continue
            scaled = [(px * scale, py * scale) for px, py in ring]
            draw.polygon(scaled, fill=color)

    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


def make_cur(frames: list[tuple[bytes, int, int]]) -> bytes:
    """
    Pack one or more PNG frames into a Windows .cur file.
    frames: list of (png_bytes, hotspot_x, hotspot_y)
    """
    count = len(frames)
    # File header: reserved(2) | type=2 CUR(2) | image count(2)
    header = struct.pack("<HHH", 0, 2, count)

    dir_entries = b""
    image_data = b""
    base_offset = 6 + count * 16  # header + directory

    for png_bytes, hx, hy in frames:
        img = Image.open(io.BytesIO(png_bytes))
        w, h = img.size
        # 0 means 256 in the ICO/CUR spec
        wb = w if w < 256 else 0
        hb = h if h < 256 else 0

        offset = base_offset + len(image_data)
        # Directory entry: w(1) h(1) colors(1) reserved(1) hx(2) hy(2) size(4) offset(4)
        dir_entries += struct.pack("<BBBBHHiI",
            wb, hb, 0, 0,
            hx, hy,
            len(png_bytes),
            offset,
        )
        image_data += png_bytes

    return header + dir_entries + image_data


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    output_paths = {}

    for name, (svg_file, hx_frac, hy_frac) in CURSORS.items():
        svg_path = os.path.join(SCRIPT_DIR, svg_file)
        if not os.path.exists(svg_path):
            print(f"SKIP: {svg_path} not found")
            continue

        print(f"Converting {svg_file} -> {name}.cur ...")

        frames = []
        for size in CURSOR_SIZES[name]:
            png = svg_to_png(svg_path, size)
            hx = round(hx_frac * size)
            hy = round(hy_frac * size)
            print(f"  {size}px  hotspot ({hx}, {hy})")
            frames.append((png, hx, hy))

        cur_bytes = make_cur(frames)
        out_path = os.path.join(OUT_DIR, f"{name}.cur")
        with open(out_path, "wb") as f:
            f.write(cur_bytes)

        output_paths[name] = out_path
        print(f"  Saved: {out_path}")

    write_reg(output_paths)
    write_ahk(output_paths)
    print("\nAll done!")
    print(f"  1. Double-click  cursors/install_cursors.reg  to apply normal + loading cursors.")
    print(f"  2. Run           cursors/click_cursor.ahk     (AutoHotkey v2) for click + idle animation.")
    print(f"  3. Sign out / sign back in, or run:  rundll32 user32.dll,UpdatePerUserSystemParameters")


def write_reg(paths: dict):
    def e(p):
        return p.replace("\\", "\\\\")

    lines = ["Windows Registry Editor Version 5.00", ""]
    # Only touch the four entries we care about — everything else
    # (IBeam, No, SizeAll, resize handles, etc.) is left at its current value.
    lines += ["[HKEY_CURRENT_USER\\Control Panel\\Cursors]"]

    if "normal" in paths:
        p = e(paths["normal"])
        lines += [
            f'"Arrow"="{p}"',       # normal pointer
            f'"Hand"="{p}"',        # link / hand pointer
        ]

    if "loading" in paths:
        p = e(paths["loading"])
        lines += [
            f'"AppStarting"="{p}"', # arrow + spinner (background busy)
            f'"Wait"="{p}"',        # full busy spinner
        ]

    lines += ["", ""]
    reg_path = os.path.join(OUT_DIR, "install_cursors.reg")
    with open(reg_path, "w", encoding="utf-16") as f:
        f.write("\r\n".join(lines))
    print(f"  Saved: {reg_path}")


def write_ahk(paths: dict):
    if "normal" not in paths or "click" not in paths:
        return

    normal = paths["normal"].replace("\\", "\\\\")
    click  = paths["click"].replace("\\", "\\\\")

    ahk = f"""; Steam Spring 2026 click-cursor swap
; Requires AutoHotkey v2  (https://www.autohotkey.com/)
;
; Left mouse down  -> click.cur  (frame 02, closed eye)
; Left mouse up    -> normal.cur (frame 01, open eye)

#Requires AutoHotkey v2.0

NORMAL_CUR := "{normal}"
CLICK_CUR  := "{click}"

; Apply a .cur file to Arrow and Hand slots only
SetSteamCursor(curFile) {{
    hCur := DllCall("LoadCursorFromFile", "Str", curFile, "Ptr")
    if !hCur
        return
    for id in [32512, 32649] {{   ; 32512 = Arrow, 32649 = Hand
        DllCall("SetSystemCursor",
            "Ptr", DllCall("CopyImage", "Ptr", hCur,
                           "UInt", 2, "Int", 0, "Int", 0, "UInt", 0, "Ptr"),
            "UInt", id)
    }}
    DllCall("DestroyCursor", "Ptr", hCur)
}}

~LButton::    SetSteamCursor(CLICK_CUR)
~LButton Up:: SetSteamCursor(NORMAL_CUR)

SetSteamCursor(NORMAL_CUR)
"""

    ahk_path = os.path.join(OUT_DIR, "click_cursor.ahk")
    with open(ahk_path, "w", encoding="utf-8") as f:
        f.write(ahk)
    print(f"  Saved: {ahk_path}")


if __name__ == "__main__":
    main()
