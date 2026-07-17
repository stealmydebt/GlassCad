#!/usr/bin/env python3
"""
GlassCAD -- a lightweight, cross-platform (Windows/Linux) vector editor for
designing stained-glass style art and exporting it to STL for 3D printing.

Concept
-------
You draw a network of lines ("leading" / came).  Lines can join anywhere:
at endpoints, or in the middle of an existing segment (the segment is split
automatically).  The whole line network is exported as ONE solid STL object
(the came).  Every closed region ("cell") enclosed by the lines is detected
automatically and exported as its own solid, grouped by the color you paint
it with -- so each color/material can be printed separately.

Units: 1 drawing unit = 1 millimetre.

Dependencies: Python 3.8+, tkinter (bundled on Windows; on Debian/Ubuntu:
`sudo apt install python3-tk`), and optionally Pillow (`pip install pillow`)
for image import / opacity control.

Run:  python3 glasscad.py
"""

import base64
import io
import json
import math
import os
import struct
import sys

# ----------------------------------------------------------------------------
# Optional / GUI imports (kept optional so the geometry engine is testable
# without a display).
# ----------------------------------------------------------------------------
try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, colorchooser, simpledialog
    HAS_TK = True
except ImportError:  # pragma: no cover
    HAS_TK = False

try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False
    Image = ImageTk = None


# ============================================================================
# Geometry helpers
# ============================================================================

EPS = 1e-9


def dist(p, q):
    return math.hypot(p[0] - q[0], p[1] - q[1])


def sub(a, b):
    return (a[0] - b[0], a[1] - b[1])


def cross2(a, b):
    return a[0] * b[1] - a[1] * b[0]


def signed_area(pts):
    """Shoelace signed area of a polygon given as [(x, y), ...]."""
    s = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return 0.5 * s


def point_seg_dist(p, a, b):
    """Distance from point p to segment ab, plus the closest point."""
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 < EPS:
        return dist(p, a), a
    t = ((px - ax) * dx + (py - ay) * dy) / L2
    t = max(0.0, min(1.0, t))
    c = (ax + t * dx, ay + t * dy)
    return dist(p, c), c


def point_in_triangle(p, a, b, c):
    d1 = cross2(sub(b, a), sub(p, a))
    d2 = cross2(sub(c, b), sub(p, b))
    d3 = cross2(sub(a, c), sub(p, c))
    has_neg = (d1 < -EPS) or (d2 < -EPS) or (d3 < -EPS)
    has_pos = (d1 > EPS) or (d2 > EPS) or (d3 > EPS)
    return not (has_neg and has_pos)


def point_in_polygon(p, poly):
    """Ray-casting point-in-polygon test."""
    x, y = p
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            xin = (x2 - x1) * (y - y1) / (y2 - y1) + x1
            if x < xin:
                inside = not inside
    return inside


def triangulate(poly):
    """Ear-clipping triangulation of a simple polygon.

    Accepts any winding; returns a list of ((x,y),(x,y),(x,y)) triangles
    wound counter-clockwise (matching a CCW version of the input).
    """
    pts = [tuple(p) for p in poly]
    if len(pts) < 3:
        return []
    if signed_area(pts) < 0:
        pts = pts[::-1]
    idx = list(range(len(pts)))
    tris = []
    guard = 0
    max_guard = 20 * len(pts) + 100
    while len(idx) > 3 and guard < max_guard:
        guard += 1
        n = len(idx)
        clipped = False
        for k in range(n):
            i0, i1, i2 = idx[(k - 1) % n], idx[k], idx[(k + 1) % n]
            a, b, c = pts[i0], pts[i1], pts[i2]
            if cross2(sub(b, a), sub(c, b)) <= EPS:
                continue  # reflex or degenerate corner: not an ear
            ok = True
            for j in idx:
                if j in (i0, i1, i2):
                    continue
                if point_in_triangle(pts[j], a, b, c):
                    ok = False
                    break
            if ok:
                tris.append((a, b, c))
                del idx[k]
                clipped = True
                break
        if not clipped:
            break  # give up; fall through to fan fill
    if len(idx) >= 3:
        for k in range(1, len(idx) - 1):
            tris.append((pts[idx[0]], pts[idx[k]], pts[idx[k + 1]]))
    return tris


def strip_spikes(seq):
    """Remove 'spikes' (a, b, a patterns) and duplicates from a face loop.

    Dangling (dead-end) edges show up in planar-graph face walks as spikes;
    removing them yields the underlying simple polygon.
    """
    seq = list(seq)
    changed = True
    while changed and len(seq) >= 3:
        changed = False
        n = len(seq)
        for i in range(n):
            if seq[i] == seq[(i + 2) % n]:
                for j in sorted(((i + 1) % n, (i + 2) % n), reverse=True):
                    del seq[j]
                changed = True
                break
    out = []
    for x in seq:
        if not out or out[-1] != x:
            out.append(x)
    while len(out) > 1 and out[0] == out[-1]:
        out.pop()
    return out


def find_faces(nodes, edges):
    """Find the interior faces of a planar straight-line graph.

    nodes: {id: (x, y)}   edges: iterable of (id_a, id_b)
    Returns a list of faces, each a list of node ids (a closed loop).
    Uses the classic half-edge walk: at each vertex, outgoing edges are
    sorted by angle and each half-edge's successor is the next edge in
    rotational order around its head.
    """
    adj = {}
    for a, b in edges:
        if a == b:
            continue
        adj.setdefault(a, []).append(b)
        adj.setdefault(b, []).append(a)
    for v, nbrs in adj.items():
        vx, vy = nodes[v]
        # de-dup neighbours while keeping order stable
        seen = set()
        uniq = []
        for u in nbrs:
            if u not in seen:
                seen.add(u)
                uniq.append(u)
        uniq.sort(key=lambda u: math.atan2(nodes[u][1] - vy, nodes[u][0] - vx))
        adj[v] = uniq

    visited = set()
    faces = []
    for a, b in edges:
        if a == b:
            continue
        for he in ((a, b), (b, a)):
            if he in visited:
                continue
            loop = []
            u, v = he
            while (u, v) not in visited:
                visited.add((u, v))
                loop.append(u)
                nbrs = adj[v]
                i = nbrs.index(u)
                w = nbrs[(i - 1) % len(nbrs)]
                u, v = v, w
            faces.append(loop)

    result = []
    for loop in faces:
        loop = strip_spikes(loop)
        if len(loop) < 3:
            continue
        pts = [nodes[i] for i in loop]
        area = signed_area(pts)
        if abs(area) < 1e-6:
            continue
        # Interior faces come out with one orientation, the single outer face
        # of each component with the other.  With this walk (successor = next
        # clockwise edge in screen coordinates, y pointing down) interior
        # faces have POSITIVE shoelace area.  Verified by the test-suite.
        if area > 0:
            result.append(loop)
    return result


# ============================================================================
# STL generation
# ============================================================================

def _normal(v1, v2, v3):
    ux, uy, uz = v2[0] - v1[0], v2[1] - v1[1], v2[2] - v1[2]
    vx, vy, vz = v3[0] - v1[0], v3[1] - v1[1], v3[2] - v1[2]
    nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
    L = math.sqrt(nx * nx + ny * ny + nz * nz)
    if L < EPS:
        return (0.0, 0.0, 0.0)
    return (nx / L, ny / L, nz / L)


def write_binary_stl(path, triangles, name=b"GlassCAD"):
    """triangles: list of (v1, v2, v3), each v = (x, y, z)."""
    with open(path, "wb") as f:
        header = (name + b" " * 80)[:80]
        f.write(header)
        f.write(struct.pack("<I", len(triangles)))
        for v1, v2, v3 in triangles:
            n = _normal(v1, v2, v3)
            f.write(struct.pack(
                "<12fH",
                n[0], n[1], n[2],
                v1[0], v1[1], v1[2],
                v2[0], v2[1], v2[2],
                v3[0], v3[1], v3[2],
                0))


def extrude_polygon(poly, z0, z1, out):
    """Extrude a simple polygon from z0 to z1; append triangles to `out`.

    `poly` is in standard math coordinates (x right, y up).
    """
    pts = [tuple(p) for p in poly]
    if len(pts) < 3:
        return
    if signed_area(pts) < 0:
        pts = pts[::-1]  # normalise to CCW so outward normals are correct
    tris = triangulate(pts)
    for a, b, c in tris:
        # top (normal +z)
        out.append(((a[0], a[1], z1), (b[0], b[1], z1), (c[0], c[1], z1)))
        # bottom (normal -z)
        out.append(((a[0], a[1], z0), (c[0], c[1], z0), (b[0], b[1], z0)))
    n = len(pts)
    for i in range(n):
        p = pts[i]
        q = pts[(i + 1) % n]
        p0 = (p[0], p[1], z0)
        q0 = (q[0], q[1], z0)
        q1 = (q[0], q[1], z1)
        p1 = (p[0], p[1], z1)
        out.append((p0, q0, q1))
        out.append((p0, q1, p1))


def came_triangles(nodes, edges, width, height):
    """Solid geometry of the came: one prism per segment + a joint disc
    (octagonal prism) at every node so joints are watertight-looking.
    Overlapping solids slice fine in every mainstream slicer.
    """
    out = []
    hw = width / 2.0
    for a, b in edges:
        p1, p2 = nodes[a], nodes[b]
        L = dist(p1, p2)
        if L < EPS:
            continue
        dx, dy = (p2[0] - p1[0]) / L, (p2[1] - p1[1]) / L
        nx, ny = -dy * hw, dx * hw
        rect = [
            (p1[0] + nx, p1[1] + ny),
            (p2[0] + nx, p2[1] + ny),
            (p2[0] - nx, p2[1] - ny),
            (p1[0] - nx, p1[1] - ny),
        ]
        extrude_polygon(rect, 0.0, height, out)
    r = hw / math.cos(math.pi / 8.0)  # circumscribe the octagon on the width
    for nid, p in nodes.items():
        okt = []
        for k in range(8):
            ang = (k + 0.5) * math.pi / 4.0
            okt.append((p[0] + r * math.cos(ang), p[1] + r * math.sin(ang)))
        extrude_polygon(okt, 0.0, height, out)
    return out


# ============================================================================
# Document model
# ============================================================================

class VectorLayer:
    def __init__(self, name="Layer"):
        self.kind = "vector"
        self.name = name
        self.visible = True
        self.nodes = {}          # id -> [x, y]  (world mm, y grows downward)
        self.edges = set()       # {(a, b)} with a < b
        self.paint = []          # [[x, y, "#rrggbb"], ...] seed points
        self._next_id = 1
        self._faces = None       # cached list of node-id loops

    # -- graph ops -----------------------------------------------------------
    def add_node(self, x, y):
        nid = self._next_id
        self._next_id += 1
        self.nodes[nid] = [float(x), float(y)]
        self.dirty()
        return nid

    def edge_key(self, a, b):
        return (a, b) if a < b else (b, a)

    def add_edge(self, a, b):
        if a == b:
            return
        self.edges.add(self.edge_key(a, b))
        self.dirty()

    def remove_edge(self, a, b):
        self.edges.discard(self.edge_key(a, b))
        self.dirty()

    def remove_node(self, nid):
        self.edges = {e for e in self.edges if nid not in e}
        self.nodes.pop(nid, None)
        self.dirty()

    def split_edge(self, a, b, x, y):
        """Insert a new node at (x, y) on edge (a, b)."""
        self.remove_edge(a, b)
        nid = self.add_node(x, y)
        self.add_edge(a, nid)
        self.add_edge(nid, b)
        return nid

    def merge_nodes(self, keep, drop):
        if keep == drop:
            return
        new_edges = set()
        for a, b in self.edges:
            a = keep if a == drop else a
            b = keep if b == drop else b
            if a != b:
                new_edges.add(self.edge_key(a, b))
        self.edges = new_edges
        self.nodes.pop(drop, None)
        self.dirty()

    def node_degree(self, nid):
        return sum(1 for e in self.edges if nid in e)

    def dirty(self):
        self._faces = None

    def faces(self):
        if self._faces is None:
            nd = {k: tuple(v) for k, v in self.nodes.items()}
            self._faces = find_faces(nd, self.edges)
        return self._faces

    def face_colors(self):
        """Return list of (loop, color-or-None) using the paint seed points."""
        result = []
        for loop in self.faces():
            poly = [tuple(self.nodes[i]) for i in loop]
            color = None
            for px, py, col in self.paint:
                if point_in_polygon((px, py), poly):
                    color = col
            result.append((loop, color))
        return result

    # -- (de)serialisation ----------------------------------------------------
    def to_dict(self):
        return {
            "kind": "vector", "name": self.name, "visible": self.visible,
            "nodes": {str(k): v for k, v in self.nodes.items()},
            "edges": sorted(list(e) for e in self.edges),
            "paint": self.paint,
        }

    @classmethod
    def from_dict(cls, d):
        L = cls(d.get("name", "Layer"))
        L.visible = d.get("visible", True)
        L.nodes = {int(k): [float(v[0]), float(v[1])]
                   for k, v in d.get("nodes", {}).items()}
        L.edges = {L.edge_key(int(a), int(b)) for a, b in d.get("edges", [])}
        L.paint = [[float(p[0]), float(p[1]), str(p[2])]
                   for p in d.get("paint", [])]
        L._next_id = (max(L.nodes) + 1) if L.nodes else 1
        return L


class ImageLayer:
    def __init__(self, name="Image", png_bytes=b""):
        self.kind = "image"
        self.name = name
        self.visible = True
        self.x = 0.0            # world position of top-left corner (mm)
        self.y = 0.0
        self.scale = 1.0        # mm per image pixel
        self.opacity = 0.5
        self.png_bytes = png_bytes
        self.pil = None
        self._cache_key = None
        self._cache_img = None
        if HAS_PIL and png_bytes:
            self.pil = Image.open(io.BytesIO(png_bytes)).convert("RGBA")

    def to_dict(self):
        return {
            "kind": "image", "name": self.name, "visible": self.visible,
            "x": self.x, "y": self.y, "scale": self.scale,
            "opacity": self.opacity,
            "data": base64.b64encode(self.png_bytes).decode("ascii"),
        }

    @classmethod
    def from_dict(cls, d):
        data = base64.b64decode(d.get("data", ""))
        L = cls(d.get("name", "Image"), data)
        L.visible = d.get("visible", True)
        L.x = float(d.get("x", 0))
        L.y = float(d.get("y", 0))
        L.scale = float(d.get("scale", 1))
        L.opacity = float(d.get("opacity", 0.5))
        return L


class Document:
    def __init__(self):
        self.layers = [VectorLayer("Layer 1")]
        self.active = 0
        self.came_width = 4.0    # mm
        self.came_height = 6.0   # mm
        self.cell_height = 4.0   # mm
        self.grid = 10.0         # mm
        self.path = None

    def active_layer(self):
        if 0 <= self.active < len(self.layers):
            return self.layers[self.active]
        return None

    def to_dict(self):
        return {
            "app": "GlassCAD", "version": 1,
            "came_width": self.came_width, "came_height": self.came_height,
            "cell_height": self.cell_height, "grid": self.grid,
            "active": self.active,
            "layers": [L.to_dict() for L in self.layers],
        }

    @classmethod
    def from_dict(cls, d):
        doc = cls()
        doc.came_width = float(d.get("came_width", 4.0))
        doc.came_height = float(d.get("came_height", 6.0))
        doc.cell_height = float(d.get("cell_height", 4.0))
        doc.grid = float(d.get("grid", 10.0))
        doc.layers = []
        for ld in d.get("layers", []):
            if ld.get("kind") == "image":
                doc.layers.append(ImageLayer.from_dict(ld))
            else:
                doc.layers.append(VectorLayer.from_dict(ld))
        if not doc.layers:
            doc.layers = [VectorLayer("Layer 1")]
        doc.active = min(int(d.get("active", 0)), len(doc.layers) - 1)
        return doc


# ============================================================================
# STL export of a whole document
# ============================================================================

def export_document_stl(doc, base_path):
    """Write <base>_came.stl plus one <base>_cells_<color>.stl per color.

    Returns a list of the files written.  Y is flipped (screen -> math) and
    everything is translated so the bounding-box corner sits at the origin.
    """
    all_pts = []
    for L in doc.layers:
        if L.kind == "vector" and L.visible:
            all_pts.extend(tuple(v) for v in L.nodes.values())
    if not all_pts:
        raise ValueError("Nothing to export: no visible vector geometry.")
    hw = doc.came_width / 2.0
    minx = min(p[0] for p in all_pts) - hw
    maxy = max(p[1] for p in all_pts) + hw

    def X(p):
        # flip y so the STL is not mirrored, translate bbox corner to origin
        return (p[0] - minx, maxy - p[1])

    # ---- came: merge every visible vector layer into ONE object ----
    nodes = {}
    edges = set()
    offset = 0
    for L in doc.layers:
        if L.kind != "vector" or not L.visible:
            continue
        for nid, p in L.nodes.items():
            nodes[nid + offset] = X(tuple(p))
        for a, b in L.edges:
            edges.add((a + offset, b + offset))
        offset += (max(L.nodes) + 1) if L.nodes else 1

    written = []
    came = came_triangles(nodes, edges, doc.came_width, doc.came_height)
    if came:
        path = base_path + "_came.stl"
        write_binary_stl(path, came, b"GlassCAD came")
        written.append(path)

    # ---- cells grouped by color ----
    groups = {}  # color -> triangle list
    for L in doc.layers:
        if L.kind != "vector" or not L.visible:
            continue
        for loop, color in L.face_colors():
            poly = [X(tuple(L.nodes[i])) for i in loop]
            key = color or "unpainted"
            groups.setdefault(key, [])
            extrude_polygon(poly, 0.0, doc.cell_height, groups[key])

    for color, tris in sorted(groups.items()):
        if not tris:
            continue
        tag = color.lstrip("#")
        path = base_path + "_cells_" + tag + ".stl"
        write_binary_stl(path, tris, b"GlassCAD cells")
        written.append(path)
    return written


# ============================================================================
# GUI
# ============================================================================

HIT_TOL = 9          # px hit-test tolerance
NODE_R = 3.5         # px node radius

HELP_TEXT = """GlassCAD quick help
====================

Units: 1 unit = 1 mm.

Tools (keyboard shortcut in brackets)
  Select (V)  click a node/edge to select it; drag nodes to move them.
              Drop a node onto another node to MERGE them (joins lines).
              If the active layer is an image, drag to reposition it.
  Line (L)    click to place nodes one segment at a time.
              * Click an existing node to join to it and continue from it.
              * Click the middle of an existing line to split it and join
                there -- this is how you keep the came ONE connected object.
              * Hold Shift to constrain the angle to 45-degree steps.
              * Right-click, double-click or press Esc to end the run.
  Rect (R)    drag to draw a rectangle (e.g. the outer border).
  Circle (C)  drag from centre outward (drawn as a 24-gon).
  Paint (P)   click inside a closed cell to fill it with the current color.
              Right-click inside a cell to clear its color.
  Pan (H)     drag to pan.  (Middle-mouse drag pans in any tool.)

Zoom: mouse wheel.  Delete key removes the selected node/edge.
Ctrl+Z / Ctrl+Y: undo / redo.   Ctrl+S: save.

Only CLOSED regions become cells -- shaded regions show what will export.
The came exports as one STL; cells export as one STL per color so each
color can be printed in its own material.
"""


if HAS_TK:

    class GlassCADApp(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title("GlassCAD")
            self.geometry("1200x800")
            self.doc = Document()
            self.tool = "line"
            self.current_color = "#4488cc"
            self.snap_grid = tk.BooleanVar(value=True)
            self.show_grid = tk.BooleanVar(value=True)
            # view transform: screen = world * zoom + (ox, oy)
            self.zoom = 4.0
            self.ox, self.oy = 80.0, 80.0
            # interaction state
            self.line_prev = None        # node id the next segment starts at
            self.mouse_world = (0.0, 0.0)
            self.sel_node = None
            self.sel_edge = None
            self.drag = None             # dict describing current drag
            self.undo_stack = []
            self.redo_stack = []
            self._build_ui()
            self._bind_events()
            self.refresh_layers()
            self.redraw()
            self.set_status("Line tool: click to place nodes; right-click/Esc ends the run.")

        # ------------------------------------------------------------------ UI
        def _build_ui(self):
            # menu ----------------------------------------------------------
            m = tk.Menu(self)
            fm = tk.Menu(m, tearoff=0)
            fm.add_command(label="New", command=self.file_new, accelerator="Ctrl+N")
            fm.add_command(label="Open...", command=self.file_open, accelerator="Ctrl+O")
            fm.add_command(label="Save", command=self.file_save, accelerator="Ctrl+S")
            fm.add_command(label="Save As...", command=self.file_save_as)
            fm.add_separator()
            fm.add_command(label="Import Image...", command=self.import_image)
            fm.add_command(label="Export STL...", command=self.export_stl, accelerator="Ctrl+E")
            fm.add_separator()
            fm.add_command(label="Quit", command=self.quit_app)
            m.add_cascade(label="File", menu=fm)
            em = tk.Menu(m, tearoff=0)
            em.add_command(label="Undo", command=self.undo, accelerator="Ctrl+Z")
            em.add_command(label="Redo", command=self.redo, accelerator="Ctrl+Y")
            em.add_separator()
            em.add_command(label="Delete Selected", command=self.delete_selected, accelerator="Del")
            m.add_cascade(label="Edit", menu=em)
            vm = tk.Menu(m, tearoff=0)
            vm.add_command(label="Zoom In", command=lambda: self.zoom_by(1.25))
            vm.add_command(label="Zoom Out", command=lambda: self.zoom_by(0.8))
            vm.add_command(label="Zoom to Fit", command=self.zoom_fit)
            vm.add_checkbutton(label="Show Grid", variable=self.show_grid, command=self.redraw)
            m.add_cascade(label="View", menu=vm)
            hm = tk.Menu(m, tearoff=0)
            hm.add_command(label="Quick Help", command=self.show_help)
            m.add_cascade(label="Help", menu=hm)
            self.config(menu=m)

            # toolbar --------------------------------------------------------
            bar = ttk.Frame(self, padding=(4, 3))
            bar.pack(side=tk.TOP, fill=tk.X)
            self.tool_buttons = {}
            for name, label in [("select", "Select (V)"), ("line", "Line (L)"),
                                ("rect", "Rect (R)"), ("circle", "Circle (C)"),
                                ("paint", "Paint (P)"), ("pan", "Pan (H)")]:
                b = tk.Button(bar, text=label, relief=tk.RAISED,
                              command=lambda n=name: self.set_tool(n))
                b.pack(side=tk.LEFT, padx=2)
                self.tool_buttons[name] = b
            ttk.Separator(bar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=6)
            tk.Label(bar, text="Color:").pack(side=tk.LEFT)
            self.color_btn = tk.Button(bar, text="    ", bg=self.current_color,
                                       command=self.pick_color)
            self.color_btn.pack(side=tk.LEFT, padx=3)
            ttk.Checkbutton(bar, text="Snap to grid", variable=self.snap_grid).pack(side=tk.LEFT, padx=8)
            tk.Label(bar, text="Grid (mm):").pack(side=tk.LEFT)
            self.grid_var = tk.StringVar(value=str(self.doc.grid))
            ge = ttk.Entry(bar, textvariable=self.grid_var, width=5)
            ge.pack(side=tk.LEFT)
            ge.bind("<FocusOut>", lambda e: self.apply_params())
            ge.bind("<Return>", lambda e: self.apply_params())

            # main area ------------------------------------------------------
            main = ttk.Frame(self)
            main.pack(fill=tk.BOTH, expand=True)
            self.canvas = tk.Canvas(main, bg="#fafaf7", highlightthickness=0)
            self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            side = ttk.Frame(main, padding=6, width=240)
            side.pack(side=tk.RIGHT, fill=tk.Y)
            side.pack_propagate(False)

            tk.Label(side, text="Layers", font=("TkDefaultFont", 10, "bold")).pack(anchor="w")
            self.layer_list = tk.Listbox(side, height=8, exportselection=False)
            self.layer_list.pack(fill=tk.X)
            self.layer_list.bind("<<ListboxSelect>>", self.on_layer_select)
            self.layer_list.bind("<Double-Button-1>", self.toggle_layer_visible)
            lb = ttk.Frame(side)
            lb.pack(fill=tk.X, pady=2)
            for txt, cmd in [("+Vec", self.add_vector_layer), ("+Img", self.import_image),
                             ("Up", lambda: self.move_layer(-1)), ("Dn", lambda: self.move_layer(1)),
                             ("Del", self.delete_layer)]:
                ttk.Button(lb, text=txt, width=4, command=cmd).pack(side=tk.LEFT, padx=1)
            tk.Label(side, text="(double-click a layer to show/hide)",
                     fg="#666").pack(anchor="w")

            self.img_frame = ttk.LabelFrame(side, text="Image layer", padding=4)
            self.img_frame.pack(fill=tk.X, pady=(8, 0))
            tk.Label(self.img_frame, text="Opacity").grid(row=0, column=0, sticky="w")
            self.opacity_var = tk.DoubleVar(value=0.5)
            s = ttk.Scale(self.img_frame, from_=0.05, to=1.0, variable=self.opacity_var,
                          command=lambda v: self.apply_image_props())
            s.grid(row=0, column=1, sticky="ew")
            tk.Label(self.img_frame, text="Scale (mm/px)").grid(row=1, column=0, sticky="w")
            self.imgscale_var = tk.StringVar(value="1.0")
            ie = ttk.Entry(self.img_frame, textvariable=self.imgscale_var, width=7)
            ie.grid(row=1, column=1, sticky="w")
            ie.bind("<Return>", lambda e: self.apply_image_props())
            ie.bind("<FocusOut>", lambda e: self.apply_image_props())
            self.img_frame.columnconfigure(1, weight=1)

            pf = ttk.LabelFrame(side, text="3D parameters (mm)", padding=4)
            pf.pack(fill=tk.X, pady=(8, 0))
            self.param_vars = {}
            for r, (key, label) in enumerate([("came_width", "Came width"),
                                              ("came_height", "Came height"),
                                              ("cell_height", "Cell height")]):
                tk.Label(pf, text=label).grid(row=r, column=0, sticky="w")
                v = tk.StringVar(value=str(getattr(self.doc, key)))
                e = ttk.Entry(pf, textvariable=v, width=7)
                e.grid(row=r, column=1, sticky="w")
                e.bind("<Return>", lambda ev: self.apply_params())
                e.bind("<FocusOut>", lambda ev: self.apply_params())
                self.param_vars[key] = v

            self.cells_label = tk.Label(side, text="", justify="left", fg="#444")
            self.cells_label.pack(anchor="w", pady=(8, 0))
            ttk.Button(side, text="Export STL...", command=self.export_stl).pack(fill=tk.X, pady=(10, 0))

            self.status = tk.Label(self, text="", anchor="w", bd=1, relief=tk.SUNKEN)
            self.status.pack(side=tk.BOTTOM, fill=tk.X)
            self.set_tool("line")

        def _bind_events(self):
            c = self.canvas
            c.bind("<ButtonPress-1>", self.on_press)
            c.bind("<B1-Motion>", self.on_drag)
            c.bind("<ButtonRelease-1>", self.on_release)
            c.bind("<Double-Button-1>", self.on_double)
            c.bind("<ButtonPress-3>", self.on_right)
            c.bind("<ButtonPress-2>", self.on_mid_press)
            c.bind("<B2-Motion>", self.on_mid_drag)
            c.bind("<Motion>", self.on_motion)
            c.bind("<MouseWheel>", self.on_wheel)   # Windows
            c.bind("<Button-4>", self.on_wheel)     # Linux scroll up
            c.bind("<Button-5>", self.on_wheel)     # Linux scroll down
            c.bind("<Configure>", lambda e: self.redraw())
            self.bind("<Escape>", lambda e: self.end_line_run())
            self.bind("<Delete>", lambda e: self.delete_selected())
            self.bind("<BackSpace>", lambda e: self.delete_selected())
            self.bind("<Control-z>", lambda e: self.undo())
            self.bind("<Control-y>", lambda e: self.redo())
            self.bind("<Control-s>", lambda e: self.file_save())
            self.bind("<Control-n>", lambda e: self.file_new())
            self.bind("<Control-o>", lambda e: self.file_open())
            self.bind("<Control-e>", lambda e: self.export_stl())
            for key, tool in [("v", "select"), ("l", "line"), ("r", "rect"),
                              ("c", "circle"), ("p", "paint"), ("h", "pan")]:
                self.bind(key, lambda e, t=tool: self.tool_key(e, t))
            self.protocol("WM_DELETE_WINDOW", self.quit_app)

        def tool_key(self, event, tool):
            # ignore tool shortcuts while typing in an entry box
            if isinstance(self.focus_get(), (tk.Entry, ttk.Entry)):
                return
            self.set_tool(tool)

        # ---------------------------------------------------------- transforms
        def w2s(self, x, y):
            return (x * self.zoom + self.ox, y * self.zoom + self.oy)

        def s2w(self, sx, sy):
            return ((sx - self.ox) / self.zoom, (sy - self.oy) / self.zoom)

        def maybe_snap(self, x, y):
            if self.snap_grid.get() and self.doc.grid > 0:
                g = self.doc.grid
                return (round(x / g) * g, round(y / g) * g)
            return (x, y)

        # ------------------------------------------------------------- helpers
        def set_status(self, text):
            self.status.config(text=text)

        def set_tool(self, name):
            self.tool = name
            self.end_line_run(redraw=False)
            self.sel_node = self.sel_edge = None
            for n, b in self.tool_buttons.items():
                b.config(relief=tk.SUNKEN if n == name else tk.RAISED,
                         bg="#cfe0f5" if n == name else self.cget("bg"))
            hints = {
                "select": "Select: click nodes/edges; drag nodes (drop on another node to merge). Del deletes.",
                "line": "Line: click to place nodes. Click existing lines/nodes to join. Right-click/Esc ends. Shift = 45\u00b0.",
                "rect": "Rect: drag to draw a rectangle.",
                "circle": "Circle: drag from the centre outward.",
                "paint": "Paint: click inside a closed cell to color it; right-click clears.",
                "pan": "Pan: drag to move the view. Mouse wheel zooms.",
            }
            self.set_status(hints.get(name, ""))
            self.redraw()

        def pick_color(self):
            col = colorchooser.askcolor(color=self.current_color, title="Cell color")
            if col and col[1]:
                self.current_color = col[1]
                self.color_btn.config(bg=self.current_color)

        def active_vector_layer(self, create=False):
            L = self.doc.active_layer()
            if L is not None and L.kind == "vector":
                return L
            # fall back to the topmost visible vector layer
            for i, ly in enumerate(self.doc.layers):
                if ly.kind == "vector":
                    self.doc.active = i
                    self.refresh_layers()
                    return ly
            if create:
                self.doc.layers.append(VectorLayer("Layer %d" % (len(self.doc.layers) + 1)))
                self.doc.active = len(self.doc.layers) - 1
                self.refresh_layers()
                return self.doc.layers[-1]
            return None

        # ----------------------------------------------------------- undo/redo
        def push_undo(self):
            self.undo_stack.append(json.dumps(self.doc.to_dict()))
            if len(self.undo_stack) > 80:
                self.undo_stack.pop(0)
            self.redo_stack.clear()

        def _restore(self, blob):
            path = self.doc.path
            self.doc = Document.from_dict(json.loads(blob))
            self.doc.path = path
            self.sel_node = self.sel_edge = None
            self.end_line_run(redraw=False)
            self.sync_param_fields()
            self.refresh_layers()
            self.redraw()

        def undo(self):
            if not self.undo_stack:
                return
            self.redo_stack.append(json.dumps(self.doc.to_dict()))
            self._restore(self.undo_stack.pop())

        def redo(self):
            if not self.redo_stack:
                return
            self.undo_stack.append(json.dumps(self.doc.to_dict()))
            self._restore(self.redo_stack.pop())

        # ------------------------------------------------------------ hit tests
        def hit_node(self, layer, sx, sy):
            best, bestd = None, HIT_TOL
            for nid, p in layer.nodes.items():
                px, py = self.w2s(p[0], p[1])
                d = math.hypot(px - sx, py - sy)
                if d <= bestd:
                    best, bestd = nid, d
            return best

        def hit_edge(self, layer, sx, sy):
            best, bestd, bestpt = None, HIT_TOL, None
            for a, b in layer.edges:
                pa = self.w2s(*layer.nodes[a])
                pb = self.w2s(*layer.nodes[b])
                d, c = point_seg_dist((sx, sy), pa, pb)
                if d <= bestd:
                    best, bestd, bestpt = (a, b), d, c
            if best is None:
                return None, None
            return best, self.s2w(*bestpt)

        # -------------------------------------------------------- mouse events
        def on_motion(self, e):
            self.mouse_world = self.s2w(e.x, e.y)
            x, y = self.mouse_world
            self.set_coords_status(x, y)
            if self.tool == "line" and self.line_prev is not None:
                self.redraw()  # rubber band

        def set_coords_status(self, x, y):
            base = self.status.cget("text").split("  |  ")[0]
            self.status.config(text="%s  |  x=%.1f mm  y=%.1f mm  zoom=%.0f%%"
                                    % (base, x, y, self.zoom * 100))

        def on_wheel(self, e):
            delta = e.delta if e.delta else (120 if e.num == 4 else -120)
            factor = 1.1 ** (delta / 120.0)
            self.zoom_about(e.x, e.y, factor)

        def zoom_about(self, sx, sy, factor):
            new = max(0.05, min(200.0, self.zoom * factor))
            factor = new / self.zoom
            self.zoom = new
            self.ox = sx - (sx - self.ox) * factor
            self.oy = sy - (sy - self.oy) * factor
            self.redraw()

        def zoom_by(self, factor):
            self.zoom_about(self.canvas.winfo_width() / 2,
                            self.canvas.winfo_height() / 2, factor)

        def zoom_fit(self):
            pts = []
            for L in self.doc.layers:
                if L.kind == "vector":
                    pts.extend(tuple(p) for p in L.nodes.values())
                elif L.kind == "image" and L.pil is not None:
                    pts.append((L.x, L.y))
                    pts.append((L.x + L.pil.width * L.scale,
                                L.y + L.pil.height * L.scale))
            if not pts:
                return
            minx = min(p[0] for p in pts); maxx = max(p[0] for p in pts)
            miny = min(p[1] for p in pts); maxy = max(p[1] for p in pts)
            w = max(maxx - minx, 1e-3); h = max(maxy - miny, 1e-3)
            cw = max(self.canvas.winfo_width(), 50)
            ch = max(self.canvas.winfo_height(), 50)
            self.zoom = min(cw / w, ch / h) * 0.9
            self.ox = cw / 2 - (minx + w / 2) * self.zoom
            self.oy = ch / 2 - (miny + h / 2) * self.zoom
            self.redraw()

        def on_mid_press(self, e):
            self._pan_start = (e.x, e.y, self.ox, self.oy)

        def on_mid_drag(self, e):
            sx, sy, ox, oy = self._pan_start
            self.ox = ox + (e.x - sx)
            self.oy = oy + (e.y - sy)
            self.redraw()

        def on_press(self, e):
            self.canvas.focus_set()
            if self.tool == "pan":
                self.on_mid_press(e)
                self.drag = {"kind": "pan"}
            elif self.tool == "line":
                self.line_click(e)
            elif self.tool == "select":
                self.select_press(e)
            elif self.tool == "rect":
                x, y = self.maybe_snap(*self.s2w(e.x, e.y))
                self.drag = {"kind": "rect", "start": (x, y), "cur": (x, y)}
            elif self.tool == "circle":
                x, y = self.maybe_snap(*self.s2w(e.x, e.y))
                self.drag = {"kind": "circle", "start": (x, y), "cur": (x, y)}
            elif self.tool == "paint":
                self.paint_click(e, clear=False)

        def on_drag(self, e):
            if not self.drag:
                return
            k = self.drag["kind"]
            if k == "pan":
                self.on_mid_drag(e)
            elif k in ("rect", "circle"):
                self.drag["cur"] = self.maybe_snap(*self.s2w(e.x, e.y))
                self.redraw()
            elif k == "node":
                L = self.drag["layer"]
                x, y = self.maybe_snap(*self.s2w(e.x, e.y))
                L.nodes[self.drag["node"]][0] = x
                L.nodes[self.drag["node"]][1] = y
                L.dirty()
                self.redraw()
            elif k == "image":
                L = self.drag["layer"]
                wx, wy = self.s2w(e.x, e.y)
                L.x = self.drag["img0"][0] + (wx - self.drag["w0"][0])
                L.y = self.drag["img0"][1] + (wy - self.drag["w0"][1])
                self.redraw()

        def on_release(self, e):
            if not self.drag:
                return
            k = self.drag["kind"]
            if k == "rect":
                self.finish_rect()
            elif k == "circle":
                self.finish_circle()
            elif k == "node":
                # merge if dropped on another node
                L = self.drag["layer"]
                nid = self.drag["node"]
                other = None
                for oid, p in L.nodes.items():
                    if oid == nid:
                        continue
                    px, py = self.w2s(p[0], p[1])
                    if math.hypot(px - e.x, py - e.y) <= HIT_TOL:
                        other = oid
                        break
                if other is not None:
                    L.merge_nodes(other, nid)
                    self.sel_node = other
                    self.set_status("Nodes merged.")
                self.redraw()
            self.drag = None

        def on_double(self, e):
            if self.tool == "line":
                self.end_line_run()

        def on_right(self, e):
            if self.tool == "line":
                self.end_line_run()
            elif self.tool == "paint":
                self.paint_click(e, clear=True)

        # ------------------------------------------------------------ line tool
        def line_click(self, e):
            L = self.active_vector_layer(create=True)
            wx, wy = self.s2w(e.x, e.y)
            # shift = constrain to 45 degree increments from the previous node
            if (e.state & 0x0001) and self.line_prev is not None:
                px, py = L.nodes[self.line_prev]
                ang = math.atan2(wy - py, wx - px)
                step = math.pi / 4.0
                ang = round(ang / step) * step
                d = math.hypot(wx - px, wy - py)
                wx, wy = px + d * math.cos(ang), py + d * math.sin(ang)
            sx, sy = self.w2s(wx, wy)
            self.push_undo()
            nid = self.hit_node(L, sx, sy)
            if nid is None:
                edge, wpt = self.hit_edge(L, sx, sy)
                if edge is not None:
                    nid = L.split_edge(edge[0], edge[1], wpt[0], wpt[1])
                else:
                    gx, gy = self.maybe_snap(wx, wy)
                    nid = L.add_node(gx, gy)
            if self.line_prev is not None and nid != self.line_prev:
                L.add_edge(self.line_prev, nid)
            self.line_prev = nid
            self.redraw()

        def end_line_run(self, redraw=True):
            self.line_prev = None
            if redraw:
                self.redraw()

        # --------------------------------------------------------- select tool
        def select_press(self, e):
            L = self.doc.active_layer()
            if L is not None and L.kind == "image":
                self.push_undo()
                self.drag = {"kind": "image", "layer": L,
                             "img0": (L.x, L.y), "w0": self.s2w(e.x, e.y)}
                return
            L = self.active_vector_layer()
            if L is None:
                return
            nid = self.hit_node(L, e.x, e.y)
            if nid is not None:
                self.sel_node, self.sel_edge = nid, None
                self.push_undo()
                self.drag = {"kind": "node", "layer": L, "node": nid}
                self.redraw()
                return
            edge, _ = self.hit_edge(L, e.x, e.y)
            self.sel_node = None
            self.sel_edge = edge
            self.redraw()

        def delete_selected(self):
            if isinstance(self.focus_get(), (tk.Entry, ttk.Entry)):
                return
            L = self.active_vector_layer()
            if L is None:
                return
            if self.sel_node is not None:
                self.push_undo()
                L.remove_node(self.sel_node)
                self.sel_node = None
                self.redraw()
            elif self.sel_edge is not None:
                self.push_undo()
                L.remove_edge(*self.sel_edge)
                self.sel_edge = None
                self.redraw()

        # ---------------------------------------------------------- paint tool
        def paint_click(self, e, clear):
            L = self.active_vector_layer()
            if L is None:
                return
            wx, wy = self.s2w(e.x, e.y)
            target = None
            for loop in L.faces():
                poly = [tuple(L.nodes[i]) for i in loop]
                if point_in_polygon((wx, wy), poly):
                    target = poly
                    break
            if target is None:
                self.set_status("No closed cell here -- close the outline first.")
                return
            self.push_undo()
            L.paint = [p for p in L.paint
                       if not point_in_polygon((p[0], p[1]), target)]
            if not clear:
                L.paint.append([wx, wy, self.current_color])
            self.redraw()

        # ---------------------------------------------------- rect/circle tools
        def finish_rect(self):
            (x1, y1), (x2, y2) = self.drag["start"], self.drag["cur"]
            if abs(x2 - x1) < 1e-6 or abs(y2 - y1) < 1e-6:
                self.redraw()
                return
            L = self.active_vector_layer(create=True)
            self.push_undo()
            ids = [L.add_node(x1, y1), L.add_node(x2, y1),
                   L.add_node(x2, y2), L.add_node(x1, y2)]
            for i in range(4):
                L.add_edge(ids[i], ids[(i + 1) % 4])
            self.redraw()

        def finish_circle(self, segments=24):
            (cx, cy), (px, py) = self.drag["start"], self.drag["cur"]
            r = math.hypot(px - cx, py - cy)
            if r < 1e-6:
                self.redraw()
                return
            L = self.active_vector_layer(create=True)
            self.push_undo()
            ids = []
            for k in range(segments):
                a = 2 * math.pi * k / segments
                ids.append(L.add_node(cx + r * math.cos(a), cy + r * math.sin(a)))
            for i in range(segments):
                L.add_edge(ids[i], ids[(i + 1) % segments])
            self.redraw()

        # -------------------------------------------------------------- layers
        def refresh_layers(self):
            self.layer_list.delete(0, tk.END)
            for i, L in enumerate(self.doc.layers):
                eye = "\u25cf" if L.visible else "\u25cb"
                kind = "img" if L.kind == "image" else "vec"
                self.layer_list.insert(tk.END, " %s [%s] %s" % (eye, kind, L.name))
            if self.doc.layers:
                self.layer_list.selection_clear(0, tk.END)
                self.layer_list.selection_set(self.doc.active)
            self.sync_image_panel()

        def on_layer_select(self, e=None):
            sel = self.layer_list.curselection()
            if sel:
                self.doc.active = sel[0]
                self.sel_node = self.sel_edge = None
                self.end_line_run(redraw=False)
                self.sync_image_panel()
                self.redraw()

        def toggle_layer_visible(self, e=None):
            sel = self.layer_list.curselection()
            if not sel:
                return
            L = self.doc.layers[sel[0]]
            L.visible = not L.visible
            self.doc.active = sel[0]
            self.refresh_layers()
            self.redraw()

        def add_vector_layer(self):
            self.push_undo()
            self.doc.layers.append(VectorLayer("Layer %d" % (len(self.doc.layers) + 1)))
            self.doc.active = len(self.doc.layers) - 1
            self.refresh_layers()
            self.redraw()

        def move_layer(self, d):
            i = self.doc.active
            j = i + d
            if 0 <= j < len(self.doc.layers):
                self.push_undo()
                self.doc.layers[i], self.doc.layers[j] = self.doc.layers[j], self.doc.layers[i]
                self.doc.active = j
                self.refresh_layers()
                self.redraw()

        def delete_layer(self):
            if len(self.doc.layers) <= 1:
                messagebox.showinfo("GlassCAD", "Cannot delete the last layer.")
                return
            L = self.doc.layers[self.doc.active]
            if not messagebox.askyesno("GlassCAD", "Delete layer '%s'?" % L.name):
                return
            self.push_undo()
            del self.doc.layers[self.doc.active]
            self.doc.active = max(0, self.doc.active - 1)
            self.refresh_layers()
            self.redraw()

        def sync_image_panel(self):
            L = self.doc.active_layer()
            if L is not None and L.kind == "image":
                self.opacity_var.set(L.opacity)
                self.imgscale_var.set("%g" % L.scale)

        def apply_image_props(self):
            L = self.doc.active_layer()
            if L is None or L.kind != "image":
                return
            L.opacity = float(self.opacity_var.get())
            try:
                L.scale = max(0.001, float(self.imgscale_var.get()))
            except ValueError:
                pass
            L._cache_key = None
            self.redraw()

        def import_image(self):
            if not HAS_PIL:
                messagebox.showerror(
                    "GlassCAD",
                    "Image import needs the Pillow library.\n\nInstall it with:\n    pip install pillow")
                return
            path = filedialog.askopenfilename(
                title="Import image for tracing",
                filetypes=[("Images", "*.png *.jpg *.jpeg *.gif *.bmp *.webp"),
                           ("All files", "*.*")])
            if not path:
                return
            try:
                img = Image.open(path).convert("RGBA")
            except Exception as ex:
                messagebox.showerror("GlassCAD", "Could not open image:\n%s" % ex)
                return
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            self.push_undo()
            L = ImageLayer(os.path.basename(path), buf.getvalue())
            # place under the current view, scaled to ~150 mm wide
            L.scale = 150.0 / max(img.width, 1)
            L.x, L.y = self.s2w(60, 60)
            self.doc.layers.insert(0, L)  # images at the bottom by default
            self.doc.active = 0
            self.refresh_layers()
            self.redraw()

        # ------------------------------------------------------------- params
        def apply_params(self):
            try:
                self.doc.grid = max(0.0, float(self.grid_var.get()))
            except ValueError:
                pass
            for key, var in self.param_vars.items():
                try:
                    setattr(self.doc, key, max(0.1, float(var.get())))
                except ValueError:
                    pass
            self.redraw()

        def sync_param_fields(self):
            self.grid_var.set("%g" % self.doc.grid)
            for key, var in self.param_vars.items():
                var.set("%g" % getattr(self.doc, key))

        # ------------------------------------------------------------ file ops
        def file_new(self):
            if not messagebox.askyesno("GlassCAD", "Start a new design? Unsaved changes are lost."):
                return
            self.doc = Document()
            self.undo_stack.clear()
            self.redo_stack.clear()
            self.sel_node = self.sel_edge = None
            self.end_line_run(redraw=False)
            self.sync_param_fields()
            self.refresh_layers()
            self.redraw()

        def file_open(self):
            path = filedialog.askopenfilename(
                title="Open design",
                filetypes=[("GlassCAD design", "*.sgv"), ("All files", "*.*")])
            if not path:
                return
            try:
                with open(path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                self.doc = Document.from_dict(d)
                self.doc.path = path
            except Exception as ex:
                messagebox.showerror("GlassCAD", "Could not open file:\n%s" % ex)
                return
            self.undo_stack.clear()
            self.redo_stack.clear()
            self.sync_param_fields()
            self.refresh_layers()
            self.zoom_fit()

        def file_save(self):
            if self.doc.path is None:
                self.file_save_as()
                return
            try:
                with open(self.doc.path, "w", encoding="utf-8") as f:
                    json.dump(self.doc.to_dict(), f)
                self.set_status("Saved %s" % self.doc.path)
            except Exception as ex:
                messagebox.showerror("GlassCAD", "Could not save:\n%s" % ex)

        def file_save_as(self):
            path = filedialog.asksaveasfilename(
                title="Save design", defaultextension=".sgv",
                filetypes=[("GlassCAD design", "*.sgv")])
            if not path:
                return
            self.doc.path = path
            self.file_save()

        def export_stl(self):
            path = filedialog.asksaveasfilename(
                title="Export STL (base name)", defaultextension=".stl",
                filetypes=[("STL", "*.stl")])
            if not path:
                return
            base = path[:-4] if path.lower().endswith(".stl") else path
            self.apply_params()
            try:
                files = export_document_stl(self.doc, base)
            except Exception as ex:
                messagebox.showerror("GlassCAD", "Export failed:\n%s" % ex)
                return
            messagebox.showinfo(
                "GlassCAD",
                "Exported %d file(s):\n\n%s" % (
                    len(files), "\n".join(os.path.basename(f) for f in files)))

        def quit_app(self):
            if messagebox.askyesno("GlassCAD", "Quit? Unsaved changes are lost."):
                self.destroy()

        def show_help(self):
            win = tk.Toplevel(self)
            win.title("GlassCAD help")
            txt = tk.Text(win, width=78, height=34, wrap="word")
            txt.insert("1.0", HELP_TEXT)
            txt.config(state="disabled")
            txt.pack(fill=tk.BOTH, expand=True)

        # ------------------------------------------------------------- drawing
        def redraw(self):
            c = self.canvas
            c.delete("all")
            cw = c.winfo_width()
            ch = c.winfo_height()
            if self.show_grid.get() and self.doc.grid > 0:
                self.draw_grid(cw, ch)
            # layers draw bottom (index 0) to top
            n_cells = 0
            n_painted = 0
            for li, L in enumerate(self.doc.layers):
                if not L.visible:
                    continue
                if L.kind == "image":
                    self.draw_image_layer(L)
            for li, L in enumerate(self.doc.layers):
                if not L.visible or L.kind != "vector":
                    continue
                is_active = (li == self.doc.active)
                # cells
                for loop, color in L.face_colors():
                    n_cells += 1
                    if color:
                        n_painted += 1
                    pts = []
                    for i in loop:
                        pts.extend(self.w2s(*L.nodes[i]))
                    fill = color if color else "#eeeeea"
                    c.create_polygon(*pts, fill=fill, outline="")
                # edges (drawn at real came width for a faithful preview)
                wpx = max(1.5, self.doc.came_width * self.zoom)
                for a, b in L.edges:
                    x1, y1 = self.w2s(*L.nodes[a])
                    x2, y2 = self.w2s(*L.nodes[b])
                    selected = (self.sel_edge is not None and is_active
                                and L.edge_key(a, b) == L.edge_key(*self.sel_edge))
                    col = "#d04030" if selected else "#33322f"
                    c.create_line(x1, y1, x2, y2, width=wpx, fill=col,
                                  capstyle=tk.ROUND)
                # nodes (only on the active layer, to reduce clutter)
                if is_active:
                    for nid, p in L.nodes.items():
                        x, y = self.w2s(p[0], p[1])
                        if nid == self.sel_node:
                            col = "#d04030"
                        elif nid == self.line_prev:
                            col = "#2a9d2a"
                        else:
                            col = "#888888"
                        c.create_oval(x - NODE_R, y - NODE_R, x + NODE_R, y + NODE_R,
                                      fill="white", outline=col, width=2)
            # rubber band for the line tool
            if self.tool == "line" and self.line_prev is not None:
                L = self.active_vector_layer()
                if L is not None and self.line_prev in L.nodes:
                    x1, y1 = self.w2s(*L.nodes[self.line_prev])
                    x2, y2 = self.w2s(*self.mouse_world)
                    c.create_line(x1, y1, x2, y2, dash=(4, 3), fill="#2a9d2a")
            # rubber shapes
            if self.drag and self.drag["kind"] == "rect":
                x1, y1 = self.w2s(*self.drag["start"])
                x2, y2 = self.w2s(*self.drag["cur"])
                c.create_rectangle(x1, y1, x2, y2, dash=(4, 3), outline="#2a9d2a")
            if self.drag and self.drag["kind"] == "circle":
                cx, cy = self.w2s(*self.drag["start"])
                px, py = self.w2s(*self.drag["cur"])
                r = math.hypot(px - cx, py - cy)
                c.create_oval(cx - r, cy - r, cx + r, cy + r, dash=(4, 3),
                              outline="#2a9d2a")
            self.cells_label.config(
                text="Closed cells: %d  (painted: %d)" % (n_cells, n_painted))

        def draw_grid(self, cw, ch):
            g = self.doc.grid * self.zoom
            if g < 6:
                return
            x0, y0 = self.s2w(0, 0)
            gx = self.doc.grid
            startx = math.floor(x0 / gx) * gx
            starty = math.floor(y0 / gx) * gx
            x = startx
            while True:
                sx, _ = self.w2s(x, 0)
                if sx > cw:
                    break
                major = abs(round(x / gx)) % 5 == 0
                self.canvas.create_line(sx, 0, sx, ch,
                                        fill="#dcdcd4" if major else "#ecece4")
                x += gx
            y = starty
            while True:
                _, sy = self.w2s(0, y)
                if sy > ch:
                    break
                major = abs(round(y / gx)) % 5 == 0
                self.canvas.create_line(0, sy, cw, sy,
                                        fill="#dcdcd4" if major else "#ecece4")
                y += gx

        def draw_image_layer(self, L):
            if not HAS_PIL or L.pil is None:
                return
            # target size in screen px
            w = max(1, int(L.pil.width * L.scale * self.zoom))
            h = max(1, int(L.pil.height * L.scale * self.zoom))
            if w > 6000 or h > 6000:
                return  # zoomed too far in; skip to stay responsive
            key = (w, h, round(L.opacity, 2))
            if key != L._cache_key:
                img = L.pil.resize((w, h), Image.BILINEAR)
                if L.opacity < 0.999:
                    alpha = img.getchannel("A").point(
                        lambda a: int(a * L.opacity))
                    img.putalpha(alpha)
                L._cache_img = ImageTk.PhotoImage(img)
                L._cache_key = key
            sx, sy = self.w2s(L.x, L.y)
            self.canvas.create_image(sx, sy, image=L._cache_img, anchor="nw")


def main():
    if not HAS_TK:
        sys.stderr.write(
            "GlassCAD needs tkinter.\n"
            "  Windows: tkinter ships with python.org installers.\n"
            "  Debian/Ubuntu: sudo apt install python3-tk\n"
            "  Fedora: sudo dnf install python3-tkinter\n")
        sys.exit(1)
    app = GlassCADApp()
    app.mainloop()


if __name__ == "__main__":
    main()
