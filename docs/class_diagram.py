"""Class diagram for the chapter "קשרי הגומלין בין המחלקות" (Operan project book).

Hand-made layout in matplotlib, coordinates in centimetres. The figure is 16 cm wide so
font sizes in points are the real printed sizes when the image is placed 16 cm wide.
Run:  python3 class_diagram.py  ->  class-diagram.png next to this file.
"""
import os
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties
from matplotlib.patches import FancyBboxPatch, Polygon, Rectangle
from matplotlib.lines import Line2D

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "class-diagram.png")

FONT_DIR = "/System/Library/Fonts/Supplemental/"
F_NAME = FontProperties(fname=FONT_DIR + "Arial Narrow Bold.ttf", size=9)        # class names
F_LABEL = FontProperties(fname=FONT_DIR + "Arial Narrow.ttf", size=8)            # arrow labels
F_LINK = FontProperties(fname=FONT_DIR + "Arial Narrow Bold.ttf", size=8.5)      # cross-process links
F_TITLE = FontProperties(fname=FONT_DIR + "Arial Bold.ttf", size=10.5)           # group titles
F_SUB = FontProperties(fname=FONT_DIR + "Arial Narrow Italic.ttf", size=8)       # sub-frame captions
F_NOTE = FontProperties(fname=FONT_DIR + "Arial Narrow Italic.ttf", size=8.5)    # the Shared note

INK = "#222222"
LINK = "#7A2E8C"
GROUPS = {
    "server": dict(edge="#2F5D95", face="#F3F7FC"),
    "core": dict(edge="#2E7D4F", face="#F2F9F4"),
    "app": dict(edge="#B4641C", face="#FDF6EE"),
    "shared": dict(edge="#666666", face="#F6F6F6"),
}

# ---------------------------------------------------------------- canvas
W = 16.0
BH = 0.56            # class box height
M = 0.08             # outer margin

# vertical layout, top to bottom
APP_H = 2.55
G1 = 0.7             # gap App / Core
CORE_H = 3.6
G2 = 0.7             # gap Core / Server
SERVER_H = 5.55
H = M + APP_H + G1 + CORE_H + G2 + SERVER_H + M

yA1 = H - M
yA0 = yA1 - APP_H
yC1 = yA0 - G1
yC0 = yC1 - CORE_H
yS1 = yC0 - G2
yS0 = yS1 - SERVER_H

DPI = 2400 / (W / 2.54)
fig = plt.figure(figsize=(W / 2.54, H / 2.54), dpi=DPI, facecolor="white")
ax = fig.add_axes([0, 0, 1, 1])
ax.set_xlim(0, W)
ax.set_ylim(0, H)
ax.axis("off")
renderer = fig.canvas.get_renderer()

TEXTS = []      # (artist, owner) for the overlap check
RECTS = {}      # name -> (x0, y0, x1, y1)
SEGS = []       # (x0, y0, x1, y1, tag)


def text_w(s, fp):
    t = ax.text(0, 0, s, fontproperties=fp)
    bb = t.get_window_extent(renderer)
    t.remove()
    return bb.width / DPI * 2.54


def label(x, y, s, fp=F_LABEL, ha="center", va="center", color=INK, owner=None, **kw):
    t = ax.text(x, y, s, fontproperties=fp, ha=ha, va=va, color=color, zorder=6,
                linespacing=1.05, **kw)
    TEXTS.append((t, owner))
    return t


def frame(x0, y0, x1, y1, group=None, dashed=False, title=None, title_x=None, title_fp=F_TITLE,
          caption=None, caption_xy=None, caption_ha="left"):
    if dashed:
        p = Rectangle((x0, y0), x1 - x0, y1 - y0, fill=False, ec="#8A8A8A", lw=0.8,
                      ls=(0, (4, 2.5)), zorder=1)
    else:
        g = GROUPS[group]
        p = FancyBboxPatch((x0, y0), x1 - x0, y1 - y0, boxstyle="round,pad=0,rounding_size=0.18",
                           fc=g["face"], ec=g["edge"], lw=1.3, zorder=0)
    ax.add_patch(p)
    if title:
        tx = x0 + 0.22 if title_x is None else title_x
        label(tx, y1 - 0.34, title, fp=title_fp, ha="left", color=GROUPS[group]["edge"], owner="title")
    if caption:
        cx, cy = caption_xy
        label(cx, cy, caption, fp=F_SUB, ha=caption_ha, color="#555555", owner="caption")


def cls(name, cx, cy, group, w=None, h=BH):
    if w is None:
        w = text_w(name, F_NAME) + 0.4
    x0, y0 = cx - w / 2, cy - h / 2
    ax.add_patch(FancyBboxPatch((x0, y0), w, h, boxstyle="round,pad=0,rounding_size=0.06",
                                fc="white", ec=GROUPS[group]["edge"], lw=1.0, zorder=3))
    t = ax.text(cx, cy - 0.01, name, fontproperties=F_NAME, ha="center", va="center",
                color=INK, zorder=4)
    TEXTS.append((t, name))
    RECTS[name] = (x0, y0, x0 + w, y0 + h)
    return RECTS[name]


# box edge helpers
def L(n): return RECTS[n][0]
def R(n): return RECTS[n][2]
def B(n): return RECTS[n][1]
def T(n): return RECTS[n][3]
def CX(n): return (RECTS[n][0] + RECTS[n][2]) / 2
def CY(n): return (RECTS[n][1] + RECTS[n][3]) / 2


def _unit(p, q):
    dx, dy = q[0] - p[0], q[1] - p[1]
    n = (dx * dx + dy * dy) ** 0.5
    return dx / n, dy / n


def _head(tip, d, kind, color):
    """Arrow head at `tip`, pointing along d. Returns where the line should stop."""
    ux, uy = d
    nx, ny = -uy, ux
    if kind == "open":
        ln, hw = 0.2, 0.085
        a = (tip[0] - ux * ln + nx * hw, tip[1] - uy * ln + ny * hw)
        b = (tip[0] - ux * ln - nx * hw, tip[1] - uy * ln - ny * hw)
        ax.add_line(Line2D([a[0], tip[0], b[0]], [a[1], tip[1], b[1]], color=color, lw=0.9,
                           solid_joinstyle="miter", zorder=5))
        return tip
    ln, hw = (0.2, 0.075) if kind == "filled" else (0.24, 0.1)
    a = (tip[0] - ux * ln + nx * hw, tip[1] - uy * ln + ny * hw)
    b = (tip[0] - ux * ln - nx * hw, tip[1] - uy * ln - ny * hw)
    ax.add_patch(Polygon([tip, a, b], closed=True, fc=color, ec=color, lw=0.6, zorder=5))
    return (tip[0] - ux * ln * 0.9, tip[1] - uy * ln * 0.9)


def _diamond(start, d, color):
    ux, uy = d
    nx, ny = -uy, ux
    ln, hw = 0.28, 0.095
    p0 = start
    p1 = (start[0] + ux * ln / 2 + nx * hw, start[1] + uy * ln / 2 + ny * hw)
    p2 = (start[0] + ux * ln, start[1] + uy * ln)
    p3 = (start[0] + ux * ln / 2 - nx * hw, start[1] + uy * ln / 2 - ny * hw)
    ax.add_patch(Polygon([p0, p1, p2, p3], closed=True, fc=color, ec=color, lw=0.6, zorder=5))
    return p2


def conn(points, kind, tag=""):
    """kind: 'hold' (solid, filled diamond at the owner, filled head at the part),
    'use' (dashed, open head), 'use_nohead' (dashed, no head; for bus trunks),
    'link' (thick, heads at both ends)."""
    pts = [tuple(p) for p in points]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        SEGS.append((x0, y0, x1, y1, tag))
    color = LINK if kind == "link" else INK
    start, end = pts[0], pts[-1]
    d_start = _unit(pts[0], pts[1])
    d_end = _unit(pts[-2], pts[-1])
    if kind == "hold":
        pts[0] = _diamond(start, d_start, color)
        pts[-1] = _head(end, d_end, "filled", color)
        style = dict(color=color, lw=0.95)
    elif kind == "use":
        pts[-1] = _head(end, d_end, "open", color)
        style = dict(color=color, lw=0.95, ls=(0, (3.2, 2.2)))
    elif kind == "use_nohead":
        style = dict(color=color, lw=0.95, ls=(0, (3.2, 2.2)))
    elif kind == "link":
        pts[-1] = _head(end, d_end, "big", color)
        pts[0] = _head(start, (-d_start[0], -d_start[1]), "big", color)
        style = dict(color=color, lw=1.8)
    xs, ys = zip(*pts)
    ax.add_line(Line2D(xs, ys, zorder=2.5, solid_joinstyle="miter", dash_joinstyle="miter",
                       solid_capstyle="butt", dash_capstyle="butt", **style))


# =================================================================== frames
APP_X1 = 12.2
LEG_X0 = 12.45
SERVER_X1 = 12.5
SHARED_X0 = 12.72

frame(M, yA0, APP_X1, yA1, "app", title="App (Electron + React)")
frame(M, yC0, W - M, yC1, "core", title="Operan Core", title_x=1.0)
frame(M, yS0, SERVER_X1, yS1, "server", title="Server")
frame(SHARED_X0, yS0, W - M, yS1, "shared", title="Shared")

X = 4.6     # column of BridgeClient / UiBridge / CoreApp / ServerLink

# =================================================================== App
rA1 = yA1 - 0.98
rA2 = rA1 - 1.08
cls("useOperanStore", X, rA1, "app")
cls("Screen components", 10.55, rA1, "app")
cls("CoreProcess", 1.35, rA2, "app")
cls("BridgeClient", X, rA2, "app")
cls("GraphModel", 7.55, rA2, "app")
cls("GraphView", 10.55, rA2, "app")

off = 0.13
# useOperanStore holds BridgeClient and GraphModel
conn([(X, B("useOperanStore")), (X, T("BridgeClient"))], "hold")
conn([(R("useOperanStore"), rA1 - off), (CX("GraphModel"), rA1 - off), (CX("GraphModel"), T("GraphModel"))], "hold")
label(CX("GraphModel") + 0.12, (rA1 - off + T("GraphModel")) / 2 - 0.04, "applies SNAPSH / DLTUPD", ha="left")
# screens read the store and send commands through it
conn([(L("Screen components"), rA1 + off), (R("useOperanStore"), rA1 + off)], "use")
label((L("Screen components") + R("useOperanStore")) / 2, rA1 + off + 0.2, "reads state, sends commands")
# GraphView draws GraphModel
conn([(L("GraphView"), rA2), (R("GraphModel"), rA2)], "use")
label((L("GraphView") + R("GraphModel")) / 2, rA2 + 0.18, "draws")
# CoreProcess hands port + token to BridgeClient
conn([(R("CoreProcess"), rA2), (L("BridgeClient"), rA2)], "use")
label((R("CoreProcess") + L("BridgeClient")) / 2, rA2 + 0.18, "port, token")

# =================================================================== Core
rC1 = yC1 - 0.86
rC2 = rC1 - 1.07
rC3 = rC2 - 1.07
cls("UiBridge", X, rC1, "core")
cls("CoreApp", X, rC2, "core")
cls("ServerLink", X, rC3, "core")
cls("ConfigStore", 1.5, rC3, "core")

AG_X0, AG_X1 = 8.6, 15.55
AG_Y1 = rC2 + BH / 2 + 0.5
AG_Y0 = rC3 - BH / 2 - 0.2
frame(AG_X0, AG_Y0, AG_X1, AG_Y1, dashed=True,
      caption="agent mode only (monitored computer)", caption_xy=(AG_X1 - 0.15, AG_Y1 - 0.2),
      caption_ha="right")
cls("ControlExecutor", 10.1, rC2, "core")
cls("StreamPublisher", 10.1, rC3, "core")
cls("LocalHistory", 13.7, rC2, "core")
cls("ProcessSampler", 13.7, rC3, "core")

# CoreApp holds UiBridge, ServerLink, ConfigStore and (agent mode) the agent parts
conn([(X, T("CoreApp")), (X, B("UiBridge"))], "hold")
conn([(X - 0.3, B("CoreApp")), (X - 0.3, T("ServerLink"))], "hold")
conn([(X + 0.3, T("ServerLink")), (X + 0.3, B("CoreApp"))], "use")
label(X + 0.42, (T("ServerLink") + B("CoreApp")) / 2, "server messages", ha="left")
conn([(L("CoreApp"), rC2), (CX("ConfigStore"), rC2), (CX("ConfigStore"), T("ConfigStore"))], "hold")
conn([(L("ServerLink"), rC3), (R("ConfigStore"), rC3)], "use")
label((L("ServerLink") + R("ConfigStore")) / 2, rC3 + 0.42, "address +\nfingerprint")
conn([(R("CoreApp"), rC2), (AG_X0, rC2)], "hold")
label((R("CoreApp") + AG_X0) / 2, rC2 + 0.36, "routes STRMON/STRMOF,\nRESYNC, DTLREQ, CTLREQ")
# agent parts
conn([(L("StreamPublisher"), rC3), (R("ServerLink"), rC3)], "use")
label((L("StreamPublisher") + R("ServerLink")) / 2, rC3 - 0.2, "SNAPSH / DLTUPD")
conn([(R("StreamPublisher"), rC3), (L("ProcessSampler"), rC3)], "use")
label((R("StreamPublisher") + L("ProcessSampler")) / 2, rC3 + 0.18, "samples")
conn([(R("ControlExecutor"), rC2), (L("LocalHistory"), rC2)], "use")
label((R("ControlExecutor") + L("LocalHistory")) / 2, rC2 + 0.18, "logs")
ce_x = L("ControlExecutor") + 0.55
conn([(ce_x, T("ControlExecutor")), (ce_x, rC1), (R("UiBridge"), rC1)], "use")
label((R("UiBridge") + ce_x) / 2, rC1 + 0.18, "notify")

# =================================================================== Server
rS1 = yS1 - 0.86
SF_Y1 = rS1 - BH / 2 - 0.75         # top of the "shared objects" frame
BUS = SF_Y1 - 0.32
rS2 = BUS - 0.58
rS3 = rS2 - 0.95
rS4 = rS3 - 1.15
SF_Y0 = rS4 - BH / 2 - 0.2
SF_X0, SF_X1 = 0.3, 12.3

cls("ClientHandler", 2.0, rS1, "server")
cls("OperanServer", 6.0, rS1, "server")
cls("CertificateManager", 9.9, rS1, "server")

frame(SF_X0, SF_Y0, SF_X1, SF_Y1, dashed=True)

cls("AuthService", 2.0, rS2, "server")
cls("Mailer", 2.0, rS3, "server")

ST_X0 = 3.7
w1 = max(text_w(n, F_NAME) for n in ("UserStore", "SessionStore")) + 0.4
w2 = max(text_w(n, F_NAME) for n in ("OrgStore", "MachineStore")) + 0.4
c1 = ST_X0 + 0.15 + w1 / 2
c2 = c1 + w1 / 2 + 0.25 + w2 / 2
ST_X1 = c2 + w2 / 2 + 0.15
ST_Y1 = rS2 + BH / 2 + 0.12
ST_Y0 = rS3 - BH / 2 - 0.12
frame(ST_X0, ST_Y0, ST_X1, ST_Y1, dashed=True)
cls("UserStore", c1, rS2, "server", w=w1)
cls("SessionStore", c1, rS3, "server", w=w1)
cls("OrgStore", c2, rS2, "server", w=w2)
cls("MachineStore", c2, rS3, "server", w=w2)
st_cx = (ST_X0 + ST_X1) / 2
cls("Database", st_cx, rS4, "server")

RT_X = 10.38
cls("SubscriptionManager", RT_X, rS2, "server")
cls("ConnectionRegistry", RT_X, rS3, "server")
cls("ControlRouter", RT_X, rS4, "server")

# OperanServer: one ClientHandler per client, every shared object once, certificate at startup
conn([(L("OperanServer"), rS1), (R("ClientHandler"), rS1)], "hold")
label((L("OperanServer") + R("ClientHandler")) / 2, rS1 + 0.18, "one per client")
chip = label(CX("OperanServer"), SF_Y1, "shared objects: one instance of each", fp=F_SUB, color="#444444",
             owner="caption", bbox=dict(boxstyle="square,pad=0.25", fc=GROUPS["server"]["face"], ec="#8A8A8A", lw=0.8))
conn([(CX("OperanServer"), B("OperanServer")), (CX("OperanServer"), SF_Y1 + 0.2)], "hold")
conn([(R("OperanServer"), rS1), (L("CertificateManager"), rS1)], "use")
label((R("OperanServer") + L("CertificateManager")) / 2, rS1 + 0.18, "at startup")

# ClientHandler calls: AuthService, the stores, SubscriptionManager, ControlRouter
RT_ROUTE = SF_X1 - 0.2
conn([(CX("ClientHandler"), B("ClientHandler")), (CX("ClientHandler"), T("AuthService"))], "use")
label(CX("ClientHandler") - 0.12, (B("ClientHandler") + SF_Y1) / 2, "calls", ha="right")
conn([(CX("ClientHandler"), BUS), (RT_ROUTE, BUS)], "use_nohead")
conn([(st_cx, BUS), (st_cx, ST_Y1)], "use")
conn([(RT_X, BUS), (RT_X, T("SubscriptionManager"))], "use")
conn([(RT_ROUTE, BUS), (RT_ROUTE, rS4), (R("ControlRouter"), rS4)], "use")

# AuthService uses UserStore, SessionStore and Mailer
FORK = (R("AuthService") + ST_X0) / 2
conn([(R("AuthService"), rS2), (L("UserStore"), rS2)], "use")
conn([(FORK, rS2), (FORK, rS3), (L("SessionStore"), rS3)], "use")
conn([(CX("AuthService"), B("AuthService")), (CX("Mailer"), T("Mailer"))], "use")
# all stores share one Database
conn([(st_cx, ST_Y0), (st_cx, T("Database"))], "use")
label(st_cx + 0.12, (ST_Y0 + T("Database")) / 2, "all share one Database", ha="left")
# routing classes find the agent's connection in ConnectionRegistry
conn([(RT_X, B("SubscriptionManager")), (RT_X, T("ConnectionRegistry"))], "use")
conn([(RT_X, T("ControlRouter")), (RT_X, B("ConnectionRegistry"))], "use")
label(RT_X + 0.12, (B("SubscriptionManager") + T("ConnectionRegistry")) / 2, "find the agent", ha="left")

# =================================================================== Shared
sh_cx = (SHARED_X0 + W - M) / 2
note_y1 = yS1 - 0.6
note_h = 0.72
nx0, nx1 = SHARED_X0 + 0.22, W - M - 0.22
ny0, ny1 = note_y1 - note_h, note_y1
dog = 0.18
ax.add_patch(Polygon([(nx0, ny0), (nx1, ny0), (nx1, ny1 - dog), (nx1 - dog, ny1), (nx0, ny1)],
                     closed=True, fc="#FFF8D6", ec="#A08A3C", lw=0.8, zorder=3))
ax.add_line(Line2D([nx1 - dog, nx1 - dog, nx1], [ny1, ny1 - dog, ny1 - dog], color="#A08A3C",
                   lw=0.8, zorder=3))
label((nx0 + nx1) / 2, (ny0 + ny1) / 2, "used by Server and\nOperan Core", fp=F_NOTE, owner="note")
rows_sh = [["FramedConnection"], ["Message"], ["ProcessKey"], ["ProcInfo", "ConnInfo"], ["Snapshot", "Delta"]]
sh_h = 0.5
inner0, inner1 = SHARED_X0 + 0.14, W - M - 0.14
top = ny0 - 0.22 - sh_h / 2
bottom = yS0 + 0.2 + sh_h / 2
step = (top - bottom) / (len(rows_sh) - 1)
for i, row in enumerate(rows_sh):
    y = top - i * step
    if len(row) == 1:
        cls(row[0], sh_cx, y, "shared", w=text_w("FramedConnection", F_NAME) + 0.45, h=sh_h)
    else:
        gap = 0.12
        ws = [text_w(n, F_NAME) + 0.3 for n in row]
        extra = (inner1 - inner0 - gap - sum(ws)) / 2
        ws = [w_ + extra for w_ in ws]
        x = inner0
        for n, w_ in zip(row, ws):
            cls(n, x + w_ / 2, y, "shared", w=w_, h=sh_h)
            x += w_ + gap

# =================================================================== cross-process links
gA = (yA0 + yC1) / 2
gC = (yC0 + yS1) / 2
conn([(X, B("BridgeClient")), (X, T("UiBridge"))], "link", tag="rpc")
label(X + 0.2, gA, "JSON-RPC 2.0 over local WebSocket", fp=F_LINK, ha="left", color=LINK)
tls_x = CX("ClientHandler")
conn([(X, B("ServerLink")), (X, gC), (tls_x, gC), (tls_x, T("ClientHandler"))], "link", tag="tls")
label(X + 0.2, gC, "Operan protocol over TLS 1.3", fp=F_LINK, ha="left", color=LINK)
# CoreProcess launches the Operan Core process
lx = L("CoreProcess") + 0.3
conn([(lx, B("CoreProcess")), (lx, yC1)], "use")
label(lx + 0.12, gA, "launches", ha="left")

# =================================================================== legend
lg_y1, lg_y0 = yA1, yA0
frame(LEG_X0, lg_y0, W - M, lg_y1, dashed=True)
label(LEG_X0 + 0.2, lg_y1 - 0.34, "Legend", fp=F_TITLE, ha="left", color="#444444", owner="title")
rows = [("hold", "creates and holds"), ("use", "uses / calls"), ("link", "link between\nprocesses")]
ly = lg_y1 - 0.85
for kind, text in rows:
    x0, x1 = LEG_X0 + 0.22, LEG_X0 + 1.05
    conn([(x0, ly), (x1, ly)], kind, tag="legend")
    label(x1 + 0.2, ly, text, ha="left", fp=F_LABEL if kind != "link" else F_LINK,
          color=INK if kind != "link" else LINK)
    ly -= 0.55


# =================================================================== overlap check
def bbox_cm(t):
    bb = t.get_window_extent(renderer)
    k = 2.54 / DPI
    return bb.x0 * k, bb.y0 * k, bb.x1 * k, bb.y1 * k


def rect_overlap(a, b, pad=0.0):
    return not (a[2] + pad <= b[0] or b[2] + pad <= a[0] or a[3] + pad <= b[1] or b[3] + pad <= a[1])


def seg_hits(r, s, pad=0.02):
    x0, y0, x1, y1 = s[:4]
    n = 60
    for i in range(n + 1):
        x = x0 + (x1 - x0) * i / n
        y = y0 + (y1 - y0) * i / n
        if r[0] - pad <= x <= r[2] + pad and r[1] - pad <= y <= r[3] + pad:
            return True
    return False


problems = []
fig.canvas.draw()
boxes = [(bbox_cm(t), o) for t, o in TEXTS]
for i, (a, oa) in enumerate(boxes):
    for j, (b, ob) in enumerate(boxes):
        if j <= i:
            continue
        if rect_overlap(a, b, pad=0.03):
            problems.append("text/text: %r vs %r" % (TEXTS[i][0].get_text(), TEXTS[j][0].get_text()))
    if oa in RECTS:
        continue          # a class name sits inside its own box
    for n, r in RECTS.items():
        if rect_overlap(a, r, pad=0.03):
            problems.append("label/box: %r vs %s" % (TEXTS[i][0].get_text(), n))
    for s in SEGS:
        if seg_hits(a, s):
            problems.append("label/line: %r vs segment %s" % (TEXTS[i][0].get_text(), s))
names = list(RECTS)
for i, a in enumerate(names):
    for b in names[i + 1:]:
        if rect_overlap(RECTS[a], RECTS[b], pad=0.05):
            problems.append("box/box: %s vs %s" % (a, b))

fig.savefig(OUT, dpi=DPI, facecolor="white")
print("saved", OUT, "size cm %.2f x %.2f, aspect %.3f" % (W, H, W / H))
print("\n".join(problems) if problems else "no overlaps found")
