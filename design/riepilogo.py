"""DesignCraft script for the weekly recap cover: python3 design/riepilogo.py | designcraft-cli script - --save ... --export ..."""
import json
import os

PHOTO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alan_blog.jpg")
W, H = 1280, 720
steps = []


def step(cmd, params=None):
    steps.append(f"{cmd} {json.dumps(params or {}, ensure_ascii=False)}")
    return len(steps) - 1


def ref(i):
    return f"${i}.id"


COLORS = {"ink": "#110C09", "ink2": "#1C1410", "line": "#3A2A20", "paper": "#F6EFE6", "muted": "#A89A8C",
          "yel": "#FCCA02", "green": "#7ED957", "green2": "#3FA535"}


def rect(x, y, w, h, fill=None, radius=0, stroke=None, sw=1, opacity=None, ellipse=False):
    i = step("frame.create", {"rect": [x, y, x + w, y + h], "shape": "ellipse" if ellipse else "rectangle", "content": "unassigned"})
    if fill:
        step("object.fill", {"swatch": fill, "ids": [ref(i)]})
    step("object.stroke", {"swatch": stroke, "weight": sw, "align": "inside", "ids": [ref(i)]} if stroke else {"weight": 0, "ids": [ref(i)]})
    if radius:
        step("object.cornerOptions", {"shape": "rounded", "size": radius, "ids": [ref(i)]})
    if opacity is not None:
        step("object.opacity", {"opacity": opacity, "ids": [ref(i)]})
    return i


def grad(i, stops, angle=90, kind="linear"):
    step("object.gradient", {"kind": kind, "angle": angle, "ids": [ref(i)], "target": "fill",
                             "stops": [{"location": l, "color": c, "opacity": o} for l, c, o in stops]})


def text(x, y, w, h, s, family="Fira Sans", style="Regular", size=18, color="paper", tracking=0, leading=None, align=None):
    i = step("frame.create", {"rect": [x, y, x + w, y + h], "content": "text", "text": s})
    step("selection.set", {"ids": [ref(i)]})
    attrs = {"fontFamily": family, "fontStyle": style, "size": size, "fill": color, "tracking": tracking}
    if leading:
        attrs["leading"] = {"kind": "points", "value": leading}
    step("type.char", {"attrs": attrs})
    if align:
        step("type.align", {"align": align})
    step("object.textFrameOptions", {"inset": 0, "ids": [ref(i)]})
    return i


def image(x, y, w, h, path, radius=0):
    i = step("frame.create", {"rect": [x, y, x + w, y + h], "content": "graphic"})
    step("object.stroke", {"weight": 0, "ids": [ref(i)]})
    step("file.place", {"path": path, "frame": ref(i), "embed": True})
    step("object.fit", {"mode": "fillProportionally", "ids": [ref(i)]})
    if radius:
        step("object.cornerOptions", {"shape": "rounded", "size": radius, "ids": [ref(i)]})
    return i


step("file.new", {"intent": "web", "units": "pixels", "width": W, "height": H, "pages": 1, "margins": 0})
for name, hexv in COLORS.items():
    step("swatch.create", {"name": name, "color": hexv})

rect(0, 0, W, H, fill="ink")
g = rect(620, -260, 900, 900, fill="green", ellipse=True)
grad(g, [(0, "#7ED957", 26), (50, "#3FA535", 8), (100, "#110C09", 0)], kind="radial")
g2 = rect(-300, 380, 700, 700, fill="yel", ellipse=True)
grad(g2, [(0, "#FCCA02", 14), (100, "#110C09", 0)], kind="radial")

# photo card: Alan at the blog desk
rect(756, 150, 484, 420, fill="ink2", radius=30, stroke="line", sw=2)
image(772, 166, 452, 388, PHOTO, radius=22)
fade = rect(772, 434, 452, 120, fill="ink", radius=22)
grad(fade, [(0, "#110C09", 0), (100, "#110C09", 80)], angle=-90)
rect(792, 500, 236, 38, fill="ink", radius=19, stroke="line")
rect(808, 514, 10, 10, fill="green", ellipse=True)
text(828, 508, 200, 24, "@AlanBimbatiBlog", "Fira Sans", "SemiBold", 17, "paper")

# headline
rect(72, 92, 9, 9, fill="green", ellipse=True)
text(94, 86, 600, 24, "OGNI DOMENICA A MEZZOGIORNO", "Fira Mono", "Medium", 15, "muted", 220)
HEAD = "RIEPILOGO\nDELLA\nSETTIMANA"
h = text(64, 130, 760, 300, HEAD, "Montserrat", "Black", 104, "paper", -30, leading=96)
start = len(HEAD.rsplit("\n", 1)[0].encode()) + 1
step("text.select", {"story": f"${h}.story", "anchor": start, "focus": len(HEAD.encode())})
step("type.char", {"attrs": {"fill": "yel"}})
step("text.exitToFrame")
text(70, 446, 640, 80, "Te li sei persi? Tutti i video della settimana,\ncon i loro short, in un posto solo.",
         "Fira Sans", "Light", 26, "paper", -5, leading=36)

# week strip: Sunday lit
days = ["L", "M", "M", "G", "V", "S", "D"]
for k, d in enumerate(days):
    x = 70 + k * 74
    last = k == len(days) - 1
    rect(x, 566, 58, 58, fill="yel" if last else None, radius=14, stroke=None if last else "line", sw=2)
    text(x, 580, 58, 32, d, "Montserrat", "ExtraBold", 24, "ink" if last else "muted", align="center")
rect(70, 656, 512, 4, fill="yel", radius=2)

print("\n".join(steps))
