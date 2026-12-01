#!/usr/bin/env python3
"""Build the STP Monitor into ONE self-contained dist/index.html (what Studio's editor and the app host serve).

Sources stay readable in src/ (index.html, app.js, app.css, vendor/leaflet/). The build inlines the stylesheets and
scripts and turns Leaflet's CSS images into data: URIs — all allowed by the app sandbox's CSP (script/style
'unsafe-inline', img data:). /shared/aos.js stays a same-origin <script src> (served by the host).
Usage: python3 build.py   (then commit dist/index.html)"""
import base64, os, re
HERE = os.path.dirname(os.path.abspath(__file__)); SRC = os.path.join(HERE, "src")
rd = lambda p: open(os.path.join(SRC, p), encoding="utf-8").read()

def css_inline(rel):
    css = rd(rel); base = os.path.dirname(rel)
    def data_uri(m):
        u = m.group(1).strip("'\"")
        if u.startswith(("data:", "http", "#")): return m.group(0)
        b = open(os.path.join(SRC, base, u), "rb").read()
        return "url(data:image/png;base64,%s)" % base64.b64encode(b).decode()
    return re.sub(r"url\(([^)]+)\)", data_uri, css)

html = rd("index.html")
html = re.sub(r'<link rel="stylesheet" href="([^"]+)">', lambda m: "<style>\n%s\n</style>" % css_inline(m.group(1)), html)
html = re.sub(r'<script src="((?!/)[^"]+)"></script>', lambda m: "<script>\n%s\n</script>" % rd(m.group(1)).replace("</script", "<\\/script"), html)
assert "<link rel=\"stylesheet\"" not in html and 'src="vendor' not in html and 'src="app.js' not in html
os.makedirs(os.path.join(HERE, "dist"), exist_ok=True)
open(os.path.join(HERE, "dist", "index.html"), "w", encoding="utf-8").write(html)
print("dist/index.html: %d bytes" % len(html.encode()))
