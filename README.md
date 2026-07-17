# Glass Cad

A lightweight cross-platform Python desktop editor for drawing stained-glass came networks and exporting printable 3D geometry.

## Main features

- Windows and Linux desktop UI using PySide6
- Layers with visibility, locking, names, colors, and object type
- Imported raster reference images with opacity, movement, scale, and rotation controls
- Straight segment tool: click node-to-node; snap and join at endpoints or in the middle of existing geometry
- Bézier tool: four clicks create a cubic Bézier segment
- Pencil tool for freehand curves
- Selection tool:
  - click selects one segment
  - Shift-click adds/removes segments
  - double-click selects the whole contiguous connected component
  - drag a rectangle for mass selection
  - Delete removes selected segments or images
- Basic rectangles, ellipses, zoom, pan, undo, redo, grid, and snapping
- Automatic cell generation by polygonizing the came centerline network
- Came generated as one unioned printable object
- Each enclosed cell remains a separate printable object
- Project save/open (`.sgv.json`)
- SVG export
- STL export:
  - combined fitted-sheet STL with disconnected shells in their drawn locations
  - separate came and cell STL files
  - JSON color/object manifest

## Important STL note

STL stores triangles and normally does not preserve dependable object/material identities. This application exports a combined STL for spatial arrangement and separate STL files for material assignment. The project and manifest preserve the identities and colors.

## Install

Python 3.11 or newer is recommended.

```bash
python -m venv .venv
```

Windows:

```powershell
.venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

Linux:

```bash
source .venv/bin/activate
pip install -r requirements.txt
python main.py
```

On some Linux distributions, Qt may also require standard XCB runtime libraries supplied by the distribution.

## Controls

- `V`: Select
- `L`: Straight line
- `B`: Cubic Bézier
- `P`: Pencil/freehand
- `R`: Rectangle
- `E`: Ellipse
- `Space + drag` or middle mouse: Pan
- Mouse wheel: Zoom
- `Delete`: Delete selection
- `Ctrl+Z`, `Ctrl+Shift+Z`: Undo/redo
- `Esc`: Cancel current drawing operation
- Double-click a line: select all segments connected to it
- Shift-click: add/remove from selection

## Typical workflow

1. Import a tracing image.
2. Lower its opacity and transform it as needed.
3. Draw a closed outer boundary and all internal came lines.
4. Make sure intersections touch or use snapping.
5. Choose **Geometry → Rebuild Cells**.
6. Set the desired came width, came height, cell clearance, and cell height.
7. Export STL package.
8. Load the combined STL or the separate STLs into your slicer. For multi-tool printing, assign each imported shell/object to the desired extruder.

