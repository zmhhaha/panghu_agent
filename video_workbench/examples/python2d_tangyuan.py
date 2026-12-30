"""A 3.75 s, 24 fps transparent black sesame tangyuan insert.

From the repository root run:
    python -m video_workbench.examples.python2d_tangyuan --out ./tangyuan

Requires the renderer's pinned libraries. FFmpeg is only needed for MP4 export.
The two recipes differ only in their backend. The celadon plate is a preview
backdrop and is not part of either transparent resource.
"""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from math import cos, sin, tau
from pathlib import Path
import subprocess

from PIL import Image, ImageDraw

from video_workbench.python2d_renderer import SCHEMA, render_frame, validate_recipe
from video_workbench.python2d_resource import plan_node

WIDTH, HEIGHT = 640, 360
FPS, FRAMES = 24, 90
SAMPLES = [0, 23, 36, 47, 58, 89]


def oval(x, y, rx, ry, count=80):
    return [[round(x + rx * cos(tau*i/count)), round(y + ry * sin(tau*i/count))]
            for i in range(count)]


def recipe(backend="pillow"):
    layers = []

    def add(points, color, **extra):
        layers.append(dict(kind="polygon", points=points, color=color, **extra))

    # A cast shadow, a warm white silhouette and the deep, oval seat of the filling.
    body = oval(315, 254, 201, 188, 112)
    dough = [255, 246, 224, 255]
    add(oval(351, 414, 211, 44), [71, 52, 32, 32])
    add(oval(333, 421, 157, 26), [76, 49, 26, 52])
    add(body, dough)
    opening = oval(313, 194, 151, 94)
    add(opening, [201, 146, 97, 255])
    add(oval(314, 202, 135, 80), [52, 35, 30, 255])
    add(oval(313, 218, 135, 72), [31, 22, 20, 255], clip=opening)
    add(oval(301, 184, 107, 41), [95, 73, 62, 90])
    for radius, count, color in ((3, 122, [244, 198, 145, 85]), (2, 90, [255, 248, 235, 156])):
        points = [[311 + round(113 * (i/100)**.5 * cos(i*.21)),
                   200 + round(60 * (i/100)**.5 * sin(i*.21))] for i in range(1, 101)]
        layers.append(dict(kind="particles", points=points, color=color, radius=radius,
                           count=count, period=4096))

    # Each petal translates across the bowl of dough. The intersections of six
    # curved edges form a contracting aperture over the stationary sesame paste.
    folds = []
    for index in range(6):
        theta = tau * index / 6 + .22
        x, y = cos(theta), sin(theta)

        def point(r, t):
            return [round(313 + 151 * (r*x - t*y)), round(194 + 94 * (r*y + t*x))]

        front = [point(1.02 - .37*t*t, t) for t in (i/20 for i in range(-24, 25))]
        start = 7 + (0, 7, 4, 1, 9, 5)[index]
        keys = []
        for j in range(13):
            u = j / 12
            close = u*u*(3-2*u)
            keys.append([start + 5*j, round(-160*x*close), round(-99*y*close), 1])
        add(front + [point(2.5, 1.2), point(2.5, -1.2)], dough, keys=keys, clip=body)
        # Pleats at the joins gather, then relax as the last seam settles.
        seam = [point(r, t) for r, t in [(1.01, .08), (1.09, .10), (1.17, .14),
                                         (1.24, .20), (1.32, .28), (1.21, .23),
                                         (1.13, .17), (1.05, .14)]]
        track = [[f, dx, dy, round(sin(tau*.5*j/12), 3)] for j, (f, dx, dy, _) in enumerate(keys)]
        folds.append((seam, track))
    for seam, track in folds:
        add(seam, [196, 127, 65, 69], keys=track, clip=body)

    # Translucent edge washes span the covered and uncovered regions alike.
    for i in range(7):
        edge = oval(255 + i*8, 186 + i*9, 182 + i*3, 176 + i*3, 90)
        # Clockwise outside, anticlockwise inside, sharing a cut at the right.
        add([[80, 186+i*9], [80, 34], [570, 34], [570, 477], [80, 477],
             [80, 186+i*9]] + edge[45::-1] + edge[:44:-1], [155, 87, 38, 13+i], clip=body)
    add(oval(253, 134, 89, 44), [255, 255, 250, 44], clip=body,
        keys=[[0, -8, 0, 0], [26, -8, 0, 0], [56, 0, 0, 1]])
    add(oval(225, 119, 30, 10), [255, 255, 252, 98], clip=body,
        keys=[[0, 0, 0, 0], [24, 0, 0, 0], [44, 4, 0, 1]])
    add(oval(187, 143, 8, 5), [255, 255, 251, 140], clip=body,
        keys=[[0, 0, 0, 0], [24, 0, 0, 0], [49, 4, 0, 1]])
    add(oval(341, 302, 171, 138), [251, 218, 170, 11], clip=body)
    # Map the 960 × 540 drawing board into the 640 × 360 production window.
    for layer in layers:
        for attribute in ("points", "clip"):
            if attribute in layer:
                layer[attribute] = [[round((x+160)*2/3), round((y+10)*2/3)]
                                    for x, y in layer[attribute]]
        if "keys" in layer:
            layer["keys"] = [[t, round(dx*2/3), round(dy*2/3), opacity]
                             for t, dx, dy, opacity in layer["keys"]]
        if "radius" in layer:
            layer["radius"] = round(layer["radius"] * 2/3, 2)
    return validate_recipe(dict(schema=SCHEMA, backend=backend, fps=FPS, seed=37,
                                width=WIDTH, height=HEIGHT, frame_count=FRAMES, layers=layers))


def backdrop():
    plate = Image.new("RGB", (960, 540), "#ebd5ac")
    draw = ImageDraw.Draw(plate)
    for radius, color in [(544, "#3a5c54"), (537, "#789f91"), (524, "#d2e1ce"),
                          (511, "#9bbbaf"), (508, "#e2ebd9"), (447, "#d4e7d9"),
                          (434, "#c6ddd2"), (413, "#9cbfb5"), (409, "#eff3dc"),
                          (406, "#bbd6c9")]:
        draw.polygon([tuple(p) for p in oval(476, 266, radius, round(.74 * radius), 160)], fill=color)
    return plate.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)


def write(out, backend, *, video=True):
    art = recipe(backend)
    node = plan_node("tangyuan", "sesame", art, "Fold sticky rice dough over black sesame until sealed.")
    folder = out / backend
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in (("recipe", art), ("node", node)):
        (folder / (name + ".json")).write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    plate = backdrop()
    sheet = Image.new("RGB", (1440, 540))
    checks = []
    for frame in range(FRAMES):
        png = render_frame(art, frame)
        (folder / f"{frame:03}.png").write_bytes(png)
        rgba = Image.open(BytesIO(png))
        # Exclude transparent pixels outside the silhouette.
        red = Image.new("L", rgba.size, 255)
        red.paste(rgba.getchannel("R"), mask=rgba.getchannel("A"))
        red = red.crop((205, 65, 425, 217))
        dark_pixels = sum(red.histogram()[:110])
        checks.append(dict(frame=frame, dark_pixels=dark_pixels, sha256=sha256(png).hexdigest()))
        if frame in SAMPLES:
            view = plate.copy()
            view.paste(rgba, (0, 0), rgba)
            i = SAMPLES.index(frame)
            sheet.paste(view.resize((480, 270), Image.Resampling.LANCZOS), (480*(i % 3), 270*(i // 3)))
    if not (checks[0]["dark_pixels"] > 10000 and all(c["dark_pixels"] == 0 for c in checks[-12:])):
        raise ValueError("Filling must start visible and end fully enclosed")
    (folder / "checks.json").write_text(json.dumps(checks, indent=2), encoding="utf-8")
    sheet.save(folder / "contact.png")
    if video:
        plate.save(folder / "plate.png")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-loop", "1", "-framerate", str(FPS),
                        "-i", str(folder / "plate.png"), "-framerate", str(FPS), "-i", str(folder / "%03d.png"),
                        "-filter_complex", "[0][1]overlay=0:0:shortest=1", "-frames:v", str(FRAMES),
                        "-an", "-c:v", "libx264", "-crf", "15", "-pix_fmt", "yuv420p", "-movflags",
                        "+faststart", str(folder / "tangyuan.mp4")], check=True)
    print(backend, [checks[i]["dark_pixels"] for i in SAMPLES])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--backend", choices=("pillow", "skia", "both"), default="both")
    parser.add_argument("--no-video", action="store_true")
    args = parser.parse_args()
    for backend in (("pillow", "skia") if args.backend == "both" else (args.backend,)):
        write(args.out, backend, video=not args.no_video)


if __name__ == "__main__":
    main()
