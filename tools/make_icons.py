"""Draws BoxDeck's icons, so they can be changed and made again: python tools/make_icons.py

- plugin/BoxDeck/plugin.png: the TV's Plugin Browser (150x60, the size the pDreamy-FHD skin shows).
- plugin/BoxDeck/web/icons/: for the page (app), Watch and Remote, an SVG for the browser tab, a
  512x512 PNG for phone home screens (full square: iOS and Android round the corners themselves),
  and a web app manifest.
- app/android/: the Android app's (the Watch icon), in two layers the phone cuts to its own shape, and whole for
  Android 7; and the banner (320x180) a television's home screen shows.
- app/windows/runner/resources/store_icon.png: what the Microsoft Store package's pictures are made from (1024x1024).
The PNGs are rendered by headless Microsoft Edge (no imaging library needed)."""
import json
import os
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.join(HERE, "..", "plugin", "BoxDeck")
ICONS = os.path.join(PLUGIN, "web", "icons")
ANDROID = os.path.join(HERE, "..", "app", "android", "app", "src", "main", "res")
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

BLUE = ("#3a7ee6", "#1a4fae")   # the page's accent (#1f5fbf), as a gradient
DARK = ("#262c35", "#111418")   # the Watch and Remote pages' dark panels
WHITE, ACCENT, GREEN, RED = "#ffffff", "#5b9bff", "#3ddc84", "#ff7b72"

# Each glyph stays inside the circle Android keeps when it crops an icon (radius 205 of 256).
GLYPHS = {
    # A satellite dish over its receiver: what the plugin looks after
    "app": (BLUE, f"""
  <g transform="rotate(38 232 196)">
    <path d="M136 196 A96 96 0 0 0 328 196 Z" fill="{WHITE}"/>
    <path d="M232 196 L232 112" stroke="{WHITE}" stroke-width="16" stroke-linecap="round"/>
    <circle cx="232" cy="104" r="18" fill="{WHITE}"/>
  </g>
  <g fill="none" stroke="{WHITE}" stroke-width="16" stroke-linecap="round" opacity="0.85" transform="translate(-14 14)">
    <path d="M330 92 A44 44 0 0 1 374 136"/>
    <path d="M334 52 A88 88 0 0 1 414 132"/>
  </g>
  <rect x="124" y="304" width="264" height="92" rx="24" fill="{WHITE}"/>
  <rect x="156" y="342" width="104" height="16" rx="8" fill="#1a4fae"/>
  <circle cx="352" cy="350" r="13" fill="{GREEN}"/>"""),
    # A TV with a play button
    "watch": (DARK, f"""
  <rect x="100" y="128" width="312" height="224" rx="34" fill="none" stroke="{WHITE}" stroke-width="28"/>
  <rect x="196" y="384" width="120" height="26" rx="13" fill="{WHITE}"/>
  <path d="M226 192 L226 288 L306 240 Z" fill="{ACCENT}" stroke="{ACCENT}" stroke-width="14" stroke-linejoin="round"/>"""),
    # A remote control
    "remote": (DARK, f"""
  <rect x="188" y="76" width="136" height="360" rx="60" fill="{WHITE}"/>
  <circle cx="256" cy="120" r="12" fill="{RED}"/>
  <circle cx="256" cy="210" r="46" fill="#1b2027"/>
  <circle cx="256" cy="210" r="18" fill="{ACCENT}"/>
  <circle cx="228" cy="300" r="13" fill="#1b2027"/><circle cx="284" cy="300" r="13" fill="#1b2027"/>
  <circle cx="228" cy="344" r="13" fill="#1b2027"/><circle cx="284" cy="344" r="13" fill="#1b2027"/>
  <circle cx="256" cy="392" r="13" fill="#1b2027"/>"""),
}

# start_url, scope and icons are relative to the manifest, in icons/: the pages are one folder up
NAMES = {"app": ("BoxDeck", "../"), "watch": ("BoxDeck Watch", "../watch"), "remote": ("BoxDeck Remote", "../remote")}


def svg(name: str, rounded: bool) -> str:
    (top, bottom), glyph = GLYPHS[name]
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0" stop-color="{top}"/><stop offset="1" stop-color="{bottom}"/></linearGradient></defs>
  <rect width="512" height="512" rx="{112 if rounded else 0}" fill="url(#bg)"/>{glyph}
</svg>
"""


def render(html: str, width: int, height: int, out: str) -> None:
    """Screenshots HTML at exactly width x height, with a transparent background."""
    with tempfile.TemporaryDirectory() as tmp:
        page = os.path.join(tmp, "icon.html")
        with open(page, "w", encoding="utf-8") as f:
            f.write("<!DOCTYPE html><html><head><style>html,body{margin:0;background:transparent;overflow:hidden}"
                    "</style></head><body>%s</body></html>" % html)
        subprocess.run([EDGE, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
                        "--default-background-color=00000000", "--window-size=%d,%d" % (width, height),
                        "--user-data-dir=" + os.path.join(tmp, "profile"),
                        "--screenshot=" + os.path.abspath(out), "file:///" + page.replace("\\", "/")],
                       check=True, capture_output=True, timeout=60)


def png_size(path: str) -> tuple[int, int]:
    with open(path, "rb") as f:
        d = f.read(24)
    return int.from_bytes(d[16:20], "big"), int.from_bytes(d[20:24], "big")


def android() -> None:
    (top, bottom), glyph = GLYPHS["watch"]
    big = os.path.join(ANDROID, "mipmap-xxxhdpi")
    render(svg("watch", rounded=True).replace("<svg ", '<svg width="192" height="192" ', 1), 192, 192, os.path.join(big, "ic_launcher.png"))
    # a layer is 108 wide, of which the phone shows the middle 72
    render('<svg xmlns="http://www.w3.org/2000/svg" width="432" height="432" viewBox="-128 -128 768 768">%s</svg>' % glyph, 432, 432,
           os.path.join(big, "ic_front.png"))
    os.makedirs(os.path.join(ANDROID, "drawable-xhdpi"), exist_ok=True)
    render('<div style="display:flex;align-items:center;justify-content:center;gap:14px;width:320px;height:180px;'
           'background:linear-gradient(135deg,%s,%s)">%s<span style="font:700 36px \'Segoe UI\',sans-serif;color:#fff;'
           'white-space:nowrap;letter-spacing:-0.5px">BoxDeck TV</span></div>'
           % (top, bottom, svg("watch", rounded=False).replace("<svg ", '<svg width="80" height="80" ', 1)
              .replace('fill="url(#bg)"', 'fill="none"')), 320, 180, os.path.join(ANDROID, "drawable-xhdpi", "tv_banner.png"))
    head = '<?xml version="1.0" encoding="utf-8"?>\n<!-- Made by tools/make_icons.py -->\n'
    files = {"drawable/ic_back.xml": '<shape xmlns:android="http://schemas.android.com/apk/res/android">\n'
                                     '    <gradient android:angle="315" android:startColor="%s" android:endColor="%s"/>\n</shape>\n' % (top, bottom),
             "mipmap-anydpi-v26/ic_launcher.xml": '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
                                                  '    <background android:drawable="@drawable/ic_back"/>\n'
                                                  '    <foreground android:drawable="@mipmap/ic_front"/>\n</adaptive-icon>\n'}
    for name, text in files.items():
        os.makedirs(os.path.dirname(os.path.join(ANDROID, name)), exist_ok=True)
        with open(os.path.join(ANDROID, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(head + text)


def windows() -> None:
    render(svg("watch", rounded=True).replace("<svg ", '<svg width="1024" height="1024" ', 1), 1024, 1024,
           os.path.join(HERE, "..", "app", "windows", "runner", "resources", "store_icon.png"))


def main() -> None:
    android()
    windows()
    os.makedirs(ICONS, exist_ok=True)
    for name, (title, start) in NAMES.items():
        with open(os.path.join(ICONS, name + ".svg"), "w", encoding="utf-8", newline="\n") as f:
            f.write(svg(name, rounded=True))
        render(svg(name, rounded=False).replace("<svg ", '<svg width="512" height="512" ', 1), 512, 512,
               os.path.join(ICONS, name + ".png"))
        manifest = {"name": title, "short_name": title.replace("BoxDeck ", ""), "start_url": start, "scope": "../",
                    "display": "browser", "background_color": DARK[1] if name != "app" else "#f4f5f7",
                    "theme_color": DARK[1] if name != "app" else BLUE[1],
                    "icons": [{"src": "%s.png" % name, "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
                              {"src": "%s.svg" % name, "sizes": "any", "type": "image/svg+xml"}]}
        with open(os.path.join(ICONS, name + ".webmanifest"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(manifest, f, indent=1)
            f.write("\n")
    # Plugin Browser: the icon and the name, light on the skin's dark grey tiles
    icon = svg("app", rounded=True).replace("<svg ", '<svg width="52" height="52" style="display:block" ', 1)
    render('<div style="display:flex;align-items:center;gap:7px;height:60px;padding-left:3px">%s'
           '<span style="font:700 25px \'Segoe UI\',sans-serif;color:#fff;letter-spacing:-0.3px">BoxDeck</span></div>'
           % icon, 150, 60, os.path.join(PLUGIN, "plugin.png"))
    for path in [os.path.join(ICONS, n + ".png") for n in NAMES] + [os.path.join(PLUGIN, "plugin.png")]:
        print(os.path.relpath(path), png_size(path), os.path.getsize(path), "bytes")


if __name__ == "__main__":
    main()
