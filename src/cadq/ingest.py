"""DWG/DXF → cadqcache ingest pipeline.

The ingest step is intentionally narrow:

1. Convert DWG → DXF if needed (via ODA File Converter).
2. Read the DXF with ezdxf.
3. Extract layers, model-space entities, text, inserts, spot heights.
4. Map layer names to ontology types.
5. Promote closed polygons / hatches into rows in the ``features`` table.

The richer enrichment passes (topology, TIN, text-to-region label join) are
left as extension points and marked with ``# TODO``; the MVP wires up enough
to answer the three example questions in the brainstorm.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import ezdxf
from ezdxf.document import Drawing
from ezdxf.entities import DXFEntity
from shapely import wkb as shp_wkb
from shapely.geometry import LineString, Point, Polygon, mapping  # noqa: F401
from shapely.geometry.base import BaseGeometry
from shapely.ops import polygonize, snap, unary_union

from cadq import config as user_config
from cadq.ontology import Match, Ontology
from cadq.store import cache_path_for, connect


# --- units ------------------------------------------------------------------

# AutoCAD INSUNITS code → (name, factor to metres).
# Ref: ezdxf.units / DXF reference.
_INSUNITS: dict[int, tuple[str, float]] = {
    0: ("unitless", 1.0),
    1: ("inches", 0.0254),
    2: ("feet", 0.3048),
    3: ("miles", 1609.344),
    4: ("millimeters", 0.001),
    5: ("centimeters", 0.01),
    6: ("meters", 1.0),
    7: ("kilometers", 1000.0),
    8: ("microinches", 2.54e-8),
    9: ("mils", 2.54e-5),
    10: ("yards", 0.9144),
    14: ("decimeters", 0.1),
}


# --- DWG → DXF --------------------------------------------------------------


def _find_oda_converter() -> str | None:
    """Locate the ODA File Converter binary if installed."""
    found, _ = find_oda_converter_with_source()
    return found


def find_oda_converter_with_source() -> tuple[str | None, str | None]:
    """Locate the ODA converter and report which mechanism found it.

    Resolution order:
    1. ``ODA_FILE_CONVERTER`` environment variable
    2. ``oda_file_converter`` user-config entry (set via ``cadq oda set-path``)
    3. ``ODAFileConverter`` on PATH
    4. Common Windows install locations
    """
    env = os.environ.get("ODA_FILE_CONVERTER")
    if env and Path(env).exists():
        return env, "env"

    cfg = user_config.get("oda_file_converter")
    if cfg and Path(cfg).exists():
        return str(cfg), "config"

    for name in ("ODAFileConverter", "ODAFileConverter.exe"):
        on_path = shutil.which(name)
        if on_path:
            return on_path, "path"

    for candidate in _oda_default_locations():
        if Path(candidate).exists():
            return candidate, "auto"
    return None, None


def _oda_default_locations() -> list[str]:
    """Return common install locations for ODA File Converter on Windows.

    ODA's installer creates a versioned folder name like
    ``ODAFileConverter 26.6.0`` so we glob those too.
    """
    out: list[str] = []
    roots = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    ]
    for root in roots:
        if not root:
            continue
        root_path = Path(root)
        if not root_path.exists():
            continue
        # Fixed legacy names
        for sub in ("ODA/ODAFileConverter", "ODA\\ODAFileConverter"):
            candidate = root_path / sub / "ODAFileConverter.exe"
            out.append(str(candidate))
        # Versioned folders e.g. "ODAFileConverter 26.6.0"
        try:
            for child in root_path.glob("ODAFileConverter*"):
                exe = child / "ODAFileConverter.exe"
                out.append(str(exe))
            oda_root = root_path / "ODA"
            if oda_root.exists():
                for child in oda_root.glob("ODAFileConverter*"):
                    exe = child / "ODAFileConverter.exe"
                    out.append(str(exe))
        except OSError:
            continue
    return out


def _dwg_to_dxf(dwg_path: Path) -> Path:
    """Convert DWG to a temporary DXF file, returning the new path."""
    converter = _find_oda_converter()
    if not converter:
        raise RuntimeError(
            "DWG input requires the free ODA File Converter and cadq "
            "could not find it. Either:\n"
            "  - run `cadq oda install` for download instructions, then\n"
            "  - run `cadq oda set-path <full path to ODAFileConverter.exe>` "
            "if it is installed in a non-standard location, or\n"
            "  - set the ODA_FILE_CONVERTER environment variable, or\n"
            "  - save the drawing as DXF in your CAD package and ingest "
            "that instead."
        )
    src_dir = Path(tempfile.mkdtemp(prefix="cadq-in-"))
    dst_dir = Path(tempfile.mkdtemp(prefix="cadq-out-"))
    staged = src_dir / dwg_path.name
    shutil.copy2(dwg_path, staged)
    # ODAFileConverter <inDir> <outDir> <outVer> <outFmt> <recurse> <audit> [filter]
    subprocess.run(
        [converter, str(src_dir), str(dst_dir), "ACAD2018", "DXF", "0", "1", "*.DWG"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    out = dst_dir / (dwg_path.stem + ".dxf")
    if not out.exists():
        raise RuntimeError(f"ODA conversion produced no DXF for {dwg_path.name}")
    return out


# --- helpers ---------------------------------------------------------------


@dataclass
class _Counters:
    entity: int = 0
    text: int = 0
    insert: int = 0
    spot: int = 0
    feature: int = 0
    per_onto: dict[str, int] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.per_onto is None:
            self.per_onto = {}

    def next_entity(self) -> int:
        self.entity += 1
        return self.entity


def _bbox(geom: BaseGeometry) -> tuple[float, float, float, float]:
    minx, miny, maxx, maxy = geom.bounds
    return minx, miny, maxx, maxy


def _polyline_points(e: DXFEntity) -> list[tuple[float, float, float]]:
    """Return [(x, y, z), ...] for LWPOLYLINE / POLYLINE."""
    pts: list[tuple[float, float, float]] = []
    if e.dxftype() == "LWPOLYLINE":
        elev = float(getattr(e.dxf, "elevation", 0.0) or 0.0)
        for x, y, *_ in e.get_points("xy"):
            pts.append((float(x), float(y), elev))
    elif e.dxftype() == "POLYLINE":
        for v in e.vertices:  # type: ignore[attr-defined]
            loc = v.dxf.location
            pts.append((float(loc.x), float(loc.y), float(loc.z)))
    return pts


def _is_closed(e: DXFEntity, pts: list[tuple[float, float, float]]) -> bool:
    if getattr(e.dxf, "flags", 0) and e.dxftype() == "POLYLINE":
        # bit 1 = closed
        if int(e.dxf.flags) & 1:
            return True
    if getattr(e, "closed", False):
        return True
    if len(pts) >= 3:
        x0, y0, _ = pts[0]
        xn, yn, _ = pts[-1]
        if abs(x0 - xn) < 1e-9 and abs(y0 - yn) < 1e-9:
            return True
    return False


def _safe_polygon(pts: list[tuple[float, float, float]]) -> Polygon | None:
    if len(pts) < 3:
        return None
    ring = [(p[0], p[1]) for p in pts]
    if ring[0] != ring[-1]:
        ring.append(ring[0])
    try:
        poly = Polygon(ring)
        if not poly.is_valid:
            poly = poly.buffer(0)
        if poly.is_empty or poly.area <= 0:
            return None
        return poly
    except Exception:
        return None


def _slug(s: str) -> str:
    keep = []
    for ch in s.lower():
        if ch.isalnum():
            keep.append(ch)
        elif ch in "-_/.":
            keep.append("-")
        else:
            keep.append("-")
    out = "".join(keep).strip("-")
    while "--" in out:
        out = out.replace("--", "-")
    return out or uuid.uuid4().hex[:8]


# --- main entry point ------------------------------------------------------


def ingest(
    source: str | Path,
    *,
    rules: str | Path | None = None,
    cache: str | Path | None = None,
) -> Path:
    """Ingest a DWG or DXF file into a `.cadqcache` and return its path."""
    source = Path(source).expanduser().resolve()
    if not source.exists():
        raise FileNotFoundError(source)

    suffix = source.suffix.lower()
    if suffix == ".dwg":
        dxf_path = _dwg_to_dxf(source)
    elif suffix == ".dxf":
        dxf_path = source
    else:
        raise ValueError(f"Unsupported input: {source.suffix}. Use .dwg or .dxf.")

    cache_path = Path(cache).expanduser().resolve() if cache else cache_path_for(source)
    if cache_path.exists():
        cache_path.unlink()

    onto = Ontology.load(rules)
    doc = ezdxf.readfile(str(dxf_path))

    con = connect(cache_path)
    try:
        _write_drawing_meta(con, source, doc)
        _write_layers(con, doc, onto)
        counters = _Counters()
        _write_entities(con, doc, counters)
        _build_features_from_polylines(con, doc, onto, counters)
        _build_features_from_hatches(con, doc, onto, counters)
        _build_features_from_inserts(con, doc, onto, counters)
        _build_features_from_polygonize(con, doc, onto, counters)
        _build_line_features(con, doc, onto, counters)
        _extract_spot_elevations(con, doc, onto, counters)
        _build_features_from_label_driven_polygonize(con, onto, counters)
        _label_features_from_text(con, onto)
        _drop_unpromoted_pending_features(con)
        _dedupe_tree_features(con)
        _update_extents_from_entities(con)
        con.commit()
    finally:
        con.close()

    return cache_path


def _write_drawing_meta(con, source: Path, doc: Drawing) -> None:
    insunits = int(doc.header.get("$INSUNITS", 0) or 0)
    units_name, units_to_m = _INSUNITS.get(insunits, ("unknown", 1.0))
    ext_min = doc.header.get("$EXTMIN", (0.0, 0.0, 0.0))
    ext_max = doc.header.get("$EXTMAX", (0.0, 0.0, 0.0))
    has_geo = "GEODATA" in (o.dxftype() for o in doc.objects)
    con.execute(
        """
        INSERT OR REPLACE INTO drawing
        VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            str(source),
            doc.dxfversion,
            insunits,
            units_name,
            units_to_m,
            float(ext_min[0]), float(ext_min[1]), float(ext_min[2]),
            float(ext_max[0]), float(ext_max[1]), float(ext_max[2]),
            has_geo,
            datetime.now(timezone.utc).replace(tzinfo=None),
        ],
    )


def _write_layers(con, doc: Drawing, onto: Ontology) -> None:
    for layer in doc.layers:
        name = layer.dxf.name
        m = onto.classify_layer(name)
        con.execute(
            """
            INSERT OR REPLACE INTO layers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                name,
                int(getattr(layer.dxf, "color", 7) or 7),
                str(getattr(layer.dxf, "linetype", "") or ""),
                bool(layer.is_frozen()),
                bool(layer.is_off()),
                bool(layer.is_locked()),
                m.ontology if m else None,
                m.confidence if m else None,
                m.rule if m else None,
            ],
        )
        # Log every match for explain.
        if m:
            for cand in onto.all_layer_matches(name):
                con.execute(
                    "INSERT INTO ontology_log VALUES (?, ?, ?, ?, ?, ?)",
                    ["layer", name, cand.rule, cand.ontology, cand.confidence, None],
                )


def _write_entities(con, doc: Drawing, counters: _Counters) -> None:
    msp = doc.modelspace()
    for e in msp:
        kind = e.dxftype()
        layer = e.dxf.layer
        handle = e.dxf.handle
        try:
            if kind in ("LWPOLYLINE", "POLYLINE"):
                pts = _polyline_points(e)
                if len(pts) < 2:
                    continue
                closed = _is_closed(e, pts)
                if closed and len(pts) >= 3:
                    geom: BaseGeometry | None = _safe_polygon(pts)
                else:
                    geom = LineString([(p[0], p[1]) for p in pts])
                if geom is None or geom.is_empty:
                    continue
                zs = [p[2] for p in pts]
                eid = counters.next_entity()
                bx0, by0, bx1, by1 = _bbox(geom)
                con.execute(
                    """
                    INSERT INTO entities VALUES
                    (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        eid, handle, kind, layer, closed,
                        float(min(zs)), float(max(zs)),
                        bx0, by0, bx1, by1,
                        bytes(geom.wkb), zs,
                        json.dumps({"vertex_count": len(pts)}),
                    ],
                )

            elif kind in ("LINE",):
                start = (float(e.dxf.start.x), float(e.dxf.start.y))
                end = (float(e.dxf.end.x), float(e.dxf.end.y))
                geom = LineString([start, end])
                zs = [float(e.dxf.start.z), float(e.dxf.end.z)]
                eid = counters.next_entity()
                bx0, by0, bx1, by1 = _bbox(geom)
                con.execute(
                    "INSERT INTO entities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        eid, handle, kind, layer, False,
                        float(min(zs)), float(max(zs)),
                        bx0, by0, bx1, by1,
                        bytes(geom.wkb), zs, json.dumps({}),
                    ],
                )

            elif kind in ("CIRCLE",):
                c = e.dxf.center
                r = float(e.dxf.radius)
                geom = Point(float(c.x), float(c.y)).buffer(r)
                eid = counters.next_entity()
                bx0, by0, bx1, by1 = _bbox(geom)
                con.execute(
                    "INSERT INTO entities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        eid, handle, kind, layer, True,
                        float(c.z), float(c.z),
                        bx0, by0, bx1, by1,
                        bytes(geom.wkb), [float(c.z)],
                        json.dumps({"radius": r}),
                    ],
                )

            elif kind in ("HATCH",):
                # Convert each polygon path into a polygon row.
                for path in e.paths:  # type: ignore[attr-defined]
                    try:
                        verts = [(float(v[0]), float(v[1])) for v in path.vertices]  # type: ignore[attr-defined]
                    except Exception:
                        continue
                    poly = _safe_polygon([(x, y, 0.0) for x, y in verts])
                    if poly is None:
                        continue
                    eid = counters.next_entity()
                    bx0, by0, bx1, by1 = _bbox(poly)
                    con.execute(
                        "INSERT INTO entities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            eid, handle, kind, layer, True,
                            0.0, 0.0,
                            bx0, by0, bx1, by1,
                            bytes(poly.wkb), [0.0],
                            json.dumps({"pattern": str(getattr(e.dxf, "pattern_name", "") or "")}),
                        ],
                    )

            elif kind in ("TEXT", "MTEXT"):
                text = (e.plain_text() if kind == "MTEXT" else e.dxf.text) or ""
                ip = getattr(e.dxf, "insert", None) or e.dxf.align_point
                eid = counters.next_entity()
                con.execute(
                    "INSERT INTO entities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        eid, handle, kind, layer, False,
                        float(ip.z), float(ip.z),
                        float(ip.x), float(ip.y), float(ip.x), float(ip.y),
                        bytes(Point(float(ip.x), float(ip.y)).wkb), [float(ip.z)],
                        json.dumps({}),
                    ],
                )
                counters.text += 1
                con.execute(
                    "INSERT INTO texts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        counters.text, eid, layer, text,
                        float(ip.x), float(ip.y), float(ip.z),
                        float(getattr(e.dxf, "height", 0.0) or 0.0),
                        float(getattr(e.dxf, "rotation", 0.0) or 0.0),
                        kind.lower(),
                    ],
                )

            elif kind == "INSERT":
                ip = e.dxf.insert
                eid = counters.next_entity()
                con.execute(
                    "INSERT INTO entities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        eid, handle, kind, layer, False,
                        float(ip.z), float(ip.z),
                        float(ip.x), float(ip.y), float(ip.x), float(ip.y),
                        bytes(Point(float(ip.x), float(ip.y)).wkb), [float(ip.z)],
                        json.dumps({"block": e.dxf.name}),
                    ],
                )
                counters.insert += 1
                con.execute(
                    "INSERT INTO inserts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        counters.insert, eid, e.dxf.name, layer,
                        float(ip.x), float(ip.y), float(ip.z),
                        float(getattr(e.dxf, "rotation", 0.0) or 0.0),
                        float(getattr(e.dxf, "xscale", 1.0) or 1.0),
                        float(getattr(e.dxf, "yscale", 1.0) or 1.0),
                        float(getattr(e.dxf, "zscale", 1.0) or 1.0),
                    ],
                )
                # Also extract any ATTRIBs as text rows.
                for attrib in e.attribs:  # type: ignore[attr-defined]
                    counters.text += 1
                    aip = attrib.dxf.insert
                    con.execute(
                        "INSERT INTO texts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            counters.text, eid, layer, str(attrib.dxf.text or ""),
                            float(aip.x), float(aip.y), float(aip.z),
                            float(getattr(attrib.dxf, "height", 0.0) or 0.0),
                            float(getattr(attrib.dxf, "rotation", 0.0) or 0.0),
                            "attrib",
                        ],
                    )
        except Exception:
            # Per-entity failures must not abort the whole ingest.
            # TODO: surface these in `cadq ingest --verbose`.
            continue


def _layer_ontology(con, layer: str) -> tuple[str | None, float | None]:
    row = con.execute(
        "SELECT ontology_type, ontology_conf FROM layers WHERE name = ?",
        [layer],
    ).fetchone()
    return (row[0], row[1]) if row else (None, None)


def _units_to_m(con) -> float:
    row = con.execute("SELECT units_to_m FROM drawing WHERE id=1").fetchone()
    return float(row[0]) if row else 1.0


def _new_feature_id(con, ontology: str, counters: _Counters) -> str:
    base = ontology.split(".")[-1] if ontology else "feature"
    base = _slug(base)
    counters.per_onto[base] = counters.per_onto.get(base, 0) + 1
    candidate = f"{base}-{counters.per_onto[base]}"
    counters.feature += 1
    # Defensive: ensure uniqueness if a previous run sneaked in.
    row = con.execute("SELECT 1 FROM features WHERE id=?", [candidate]).fetchone()
    if row:
        candidate = f"{base}-{uuid.uuid4().hex[:6]}"
    return candidate


def _build_features_from_polylines(con, doc, onto: Ontology, counters: _Counters) -> None:
    units_to_m = _units_to_m(con)
    rows = con.execute(
        """
        SELECT id, handle, layer, kind, is_closed, wkb, z_min, z_max
        FROM entities
        WHERE kind IN ('LWPOLYLINE', 'POLYLINE') AND is_closed = TRUE
        """
    ).fetchall()
    for eid, handle, layer, kind, is_closed, wkb_bytes, zmin, zmax in rows:
        ontology_type, conf = _layer_ontology(con, layer)
        # Contours and similar line-natured ontologies should not become
        # polygon features even when the source polyline happens to close.
        if ontology_type and ontology_type.startswith(
            ("survey.contour", "survey.surface", "building.roof")
        ):
            continue
        try:
            geom = shp_wkb.loads(bytes(wkb_bytes))
        except Exception:
            continue
        if not isinstance(geom, Polygon):
            continue
        area_du = float(geom.area)
        area_m2 = area_du * units_to_m * units_to_m
        # Unmapped layers: emit a pending feature so the labelling pass can
        # promote it via label_hints (e.g. 'Pond' → landscape.water).
        # Unpromoted pending features are dropped at the end of ingest.
        is_pending = ontology_type is None
        slug_ontology = ontology_type or "pending"
        fid = _new_feature_id(con, slug_ontology, counters)
        rule = "layer-ontology" if ontology_type else "unmapped-polygon-pending"
        evidence = [{
            "handle": handle, "layer": layer, "rule": rule,
            "kind": kind, "confidence": conf,
        }]
        con.execute(
            """
            INSERT INTO features VALUES
            (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                fid, ontology_type, None, layer, "polygon",
                bytes(geom.wkb), area_du, area_m2,
                None, None,
                float(zmin), float(zmax),
                conf, json.dumps(evidence),
            ],
        )
        con.execute(
            "INSERT INTO ontology_log VALUES (?, ?, ?, ?, ?, ?)",
            ["feature", fid, rule, ontology_type, conf, layer],
        )
        # Mark pending rows so cleanup is unambiguous even if a later pass
        # adds other NULL-ontology features.
        if is_pending:
            con.execute(
                "INSERT INTO ontology_log VALUES (?, ?, ?, ?, ?, ?)",
                ["feature", fid, "pending-await-label-hint", None, None, layer],
            )


def _build_features_from_hatches(con, doc, onto: Ontology, counters: _Counters) -> None:
    units_to_m = _units_to_m(con)
    rows = con.execute(
        """
        SELECT id, handle, layer, wkb, attrs
        FROM entities
        WHERE kind = 'HATCH'
        """
    ).fetchall()
    for eid, handle, layer, wkb_bytes, attrs_json in rows:
        attrs = json.loads(attrs_json or "{}")
        pattern = attrs.get("pattern")
        layer_onto, layer_conf = _layer_ontology(con, layer)
        hatch_onto = onto.hatch_hint(pattern)
        ontology_type = layer_onto or hatch_onto
        if not ontology_type:
            continue
        # Boost confidence when both signals agree.
        conf = layer_conf or 0.5
        rule = "layer-ontology"
        if layer_onto and hatch_onto and layer_onto == hatch_onto:
            conf = min(1.0, (layer_conf or 0.5) + 0.1)
            rule = "layer+hatch"
        elif hatch_onto and not layer_onto:
            conf = 0.6
            rule = "hatch-pattern"
        try:
            geom = shp_wkb.loads(bytes(wkb_bytes))
        except Exception:
            continue
        if not isinstance(geom, Polygon):
            continue
        area_du = float(geom.area)
        area_m2 = area_du * units_to_m * units_to_m
        fid = _new_feature_id(con, ontology_type, counters)
        evidence = [{
            "handle": handle, "layer": layer, "rule": rule,
            "kind": "HATCH", "pattern": pattern, "confidence": conf,
        }]
        con.execute(
            """
            INSERT INTO features VALUES
            (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                fid, ontology_type, None, layer, "polygon",
                bytes(geom.wkb), area_du, area_m2,
                None, None,
                None, None,
                conf, json.dumps(evidence),
            ],
        )
        con.execute(
            "INSERT INTO ontology_log VALUES (?, ?, ?, ?, ?, ?)",
            ["feature", fid, rule, ontology_type, conf, layer],
        )


# Match things like 'RL 124.32', 'FFL 12.5', 'IL: 4.20', '+12.345'
import re as _re  # local alias to keep top-level imports tidy

_LEVEL_RE = _re.compile(
    r"""
    (?P<prefix>RL|FFL|TBM|FGL|FCL|IL|CL|GL|SL)?      # optional prefix
    \s*[:=]?\s*
    (?P<sign>[+\-])?
    (?P<value>\d{1,4}(?:\.\d{1,4})?)
    \b
    """,
    _re.IGNORECASE | _re.VERBOSE,
)


def _extract_spot_elevations(con, doc, onto: Ontology, counters: _Counters) -> None:
    """Promote text on survey/spot layers into spot_elevation rows."""
    rows = con.execute(
        """
        SELECT t.id, t.entity_id, t.layer, t.text, t.x, t.y, t.z
        FROM texts t
        """
    ).fetchall()
    for tid, eid, layer, text, x, y, z in rows:
        layer_onto, layer_conf = _layer_ontology(con, layer)
        is_spot_layer = (layer_onto or "").startswith("survey.spot_elevation")
        m = _LEVEL_RE.search(text or "")
        if not m:
            # Polyline/INSERT z still wins below.
            continue
        # Require either a spot layer or an explicit level prefix to avoid
        # treating arbitrary numbers as levels.
        prefix = m.group("prefix")
        if not is_spot_layer and not prefix:
            continue
        try:
            value = float(m.group("value"))
            if m.group("sign") == "-":
                value = -value
        except ValueError:
            continue
        confidence = 0.9 if (is_spot_layer and prefix) else (0.8 if prefix else 0.6)
        counters.spot += 1
        con.execute(
            "INSERT INTO spot_elevations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                counters.spot, eid, layer,
                float(x), float(y), float(value),
                text, confidence, "text",
            ],
        )

    # Also pick up any polyline whose elevation looks meaningful on a contour
    # layer — vertices already carry Z.  TODO: associate text labels with
    # contours to upgrade confidence.


# --- new passes: blocks, polygonize, lines, labels, extents ---------------


def _build_features_from_inserts(con, doc, onto: Ontology, counters: _Counters) -> None:
    """Promote INSERTs whose block name matches a block_rule into point features."""
    units_to_m = _units_to_m(con)  # noqa: F841 — symmetry with other builders
    rows = con.execute(
        """
        SELECT i.id, i.entity_id, i.block_name, i.layer, i.x, i.y, i.z, e.handle
        FROM inserts i
        JOIN entities e ON e.id = i.entity_id
        """
    ).fetchall()
    for _iid, _eid, block_name, layer, x, y, z, handle in rows:
        m = onto.classify_block(block_name or "")
        if m is None:
            continue
        # Use layer ontology as a confidence boost when it agrees.
        layer_onto, layer_conf = _layer_ontology(con, layer)
        conf = m.confidence
        rule = "block-name"
        if layer_onto and layer_onto == m.ontology:
            conf = min(1.0, conf + 0.05)
            rule = "block-name+layer"
        geom = Point(float(x), float(y))
        fid = _new_feature_id(con, m.ontology, counters)
        evidence = [{
            "handle": handle, "block": block_name, "layer": layer,
            "rule": rule, "confidence": conf,
        }]
        con.execute(
            """
            INSERT INTO features VALUES
            (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                fid, m.ontology, block_name, layer, "point",
                bytes(geom.wkb), None, None,
                None, None,
                float(z), float(z),
                conf, json.dumps(evidence),
            ],
        )
        con.execute(
            "INSERT INTO ontology_log VALUES (?, ?, ?, ?, ?, ?)",
            ["feature", fid, rule, m.ontology, conf, block_name],
        )


def _build_features_from_polygonize(con, doc, onto: Ontology, counters: _Counters) -> None:
    """Recover polygons from networks of open lines on the same layer.

    Many CAD authors draw boundaries (e.g. driveway edges, plot outlines) as
    a collection of LINE / open polylines that *would* form a ring if joined.
    Shapely's polygonize stitches them and we promote the result to features.
    Rings already covered by closed polylines or hatches on the same layer are
    suppressed by area-overlap.
    """
    units_to_m = _units_to_m(con)
    # Group open line entities by layer.
    rows = con.execute(
        """
        SELECT layer, wkb
        FROM entities
        WHERE kind IN ('LINE', 'LWPOLYLINE', 'POLYLINE') AND is_closed = FALSE
        """
    ).fetchall()
    by_layer: dict[str, list[BaseGeometry]] = {}
    for layer, blob in rows:
        try:
            g = shp_wkb.loads(bytes(blob))
        except Exception:
            continue
        if g.is_empty:
            continue
        by_layer.setdefault(layer, []).append(g)

    for layer, geoms in by_layer.items():
        ontology_type, layer_conf = _layer_ontology(con, layer)
        if not ontology_type:
            continue
        # Only attempt polygonization for ontologies where a region makes sense.
        if not ontology_type.startswith((
            "landscape.hardscape",
            "landscape.softscape",
            "landscape.water",
            "site.boundary",
            "building.footprint",
        )):
            continue
        try:
            merged = unary_union(geoms)
            polys = list(polygonize([merged]))
        except Exception:
            continue
        if not polys:
            continue

        # Pre-fetch existing polygon features on this layer to avoid duplicates.
        existing = con.execute(
            "SELECT wkb FROM features WHERE layer = ? AND geom_kind = 'polygon'",
            [layer],
        ).fetchall()
        existing_polys: list[BaseGeometry] = []
        for (blob,) in existing:
            try:
                existing_polys.append(shp_wkb.loads(bytes(blob)))
            except Exception:
                continue

        for poly in polys:
            if poly.is_empty or poly.area <= 0:
                continue
            # Suppress if substantially the same as an existing feature on this layer.
            duplicate = False
            for ep in existing_polys:
                inter = poly.intersection(ep).area
                if inter >= 0.95 * min(poly.area, ep.area):
                    duplicate = True
                    break
            if duplicate:
                continue
            area_du = float(poly.area)
            area_m2 = area_du * units_to_m * units_to_m
            fid = _new_feature_id(con, ontology_type, counters)
            conf = max(0.4, (layer_conf or 0.5) - 0.2)  # polygonize is inferential
            evidence = [{
                "layer": layer, "rule": "polygonize",
                "source_lines": len(geoms), "confidence": conf,
            }]
            con.execute(
                """
                INSERT INTO features VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    fid, ontology_type, None, layer, "polygon",
                    bytes(poly.wkb), area_du, area_m2,
                    None, None,
                    None, None,
                    conf, json.dumps(evidence),
                ],
            )
            con.execute(
                "INSERT INTO ontology_log VALUES (?, ?, ?, ?, ?, ?)",
                ["feature", fid, "polygonize", ontology_type, conf, layer],
            )


def _build_line_features(con, doc, onto: Ontology, counters: _Counters) -> None:
    """Promote lines/polylines on contour or boundary layers into line features.

    Includes both open and closed polylines for these ontologies — closed
    contours are still curves, not regions.
    """
    units_to_m = _units_to_m(con)
    rows = con.execute(
        """
        SELECT e.id, e.handle, e.layer, e.kind, e.wkb, e.z_min, e.z_max
        FROM entities e
        JOIN layers l ON l.name = e.layer
        WHERE e.kind IN ('LINE', 'LWPOLYLINE', 'POLYLINE')
          AND (l.ontology_type LIKE 'survey.contour%'
               OR l.ontology_type LIKE 'survey.surface%'
               OR l.ontology_type LIKE 'site.boundary%'
               OR l.ontology_type LIKE 'building.roof%')
        """
    ).fetchall()
    for _eid, handle, layer, kind, blob, zmin, zmax in rows:
        ontology_type, layer_conf = _layer_ontology(con, layer)
        if not ontology_type:
            continue
        try:
            geom = shp_wkb.loads(bytes(blob))
        except Exception:
            continue
        if geom.is_empty:
            continue
        # Closed polylines come back as Polygons after our ingest; turn them
        # into the boundary linestring for these ontologies.
        if isinstance(geom, Polygon):
            geom = LineString(geom.exterior.coords)
        length_du = float(geom.length)
        length_m = length_du * units_to_m
        fid = _new_feature_id(con, ontology_type, counters)
        evidence = [{
            "handle": handle, "layer": layer, "rule": "layer-ontology",
            "kind": kind, "confidence": layer_conf,
        }]
        con.execute(
            """
            INSERT INTO features VALUES
            (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                fid, ontology_type, None, layer, "line",
                bytes(geom.wkb), None, None,
                length_du, length_m,
                float(zmin) if zmin is not None else None,
                float(zmax) if zmax is not None else None,
                layer_conf, json.dumps(evidence),
            ],
        )
        con.execute(
            "INSERT INTO ontology_log VALUES (?, ?, ?, ?, ?, ?)",
            ["feature", fid, "line-on-layer", ontology_type, layer_conf, layer],
        )


# Layers we *exclude* from cross-layer polygonization. These are either
# annotation/control layers (whose lines aren't real boundaries) or layers
# that already produced their own features (so we don't reuse their
# exteriors as cross-layer fragments).
_LDP_LAYER_BLACKLIST_SUBSTRINGS = (
    "viewport", "grid", "north", "format", "legend",
    "control", "defpoint", "text", "anno",
    "level",            # spot-elevation tick marks etc.
    "slope",
)


# Ontologies whose existing polygon features should be subtracted from a
# label-driven polygon (so a grass region with a path through it doesn't
# include the path / building / pond etc.).
_LDP_SUBTRACT_PREFIXES = (
    "building.",
    "landscape.hardscape.",
    "landscape.water",
    "services.drainage.manhole",
)


def _build_features_from_label_driven_polygonize(
    con, onto: Ontology, counters: _Counters,
) -> None:
    """Reconstruct polygons for text labels whose boundary spans multiple
    layers (the per-layer polygonize pass can't see those).

    The pass runs for **every** non-numeric label, not just labels that
    match a ``label_hints`` rule.  This decouples geometry recovery from
    vocabulary: a label like ``MACADAM`` or ``CREEPING THYME`` still gets
    a polygon, just with the placeholder ontology ``region.unclassified``
    so the AI harness can see it via ``resolve_subject`` and either
    accept it as the answer or call ``reclassify`` to commit a real
    ontology.

    For each cluster of co-named labels:

    1. Take the bbox of all label points sharing that normalised text,
       expand it generously, and collect every line / polyline entity
       within it (regardless of layer, minus an annotation blacklist).
    2. Run ``unary_union → polygonize`` on the collected linework, with a
       ~10 cm ``snap`` fallback to bridge small endpoint gaps.
    3. Keep rings that contain at least one of the label points; pick the
       smallest such ring per label.
    4. Subtract any inner ``building.*``, ``landscape.hardscape.*`` etc.
       polygons so the resulting region excludes paths / buildings.
    5. Emit the residual as a feature with the hinted ontology when the
       label matches a hint, or ``region.unclassified`` otherwise.

    Runs *before* ``_label_features_from_text`` so labels bind to the new
    polygons through the normal flow.
    """
    units_to_m = _units_to_m(con)

    # Group all texts by normalised label, dropping numeric and level texts.
    text_rows = con.execute(
        "SELECT id, text, x, y FROM texts"
    ).fetchall()
    if not text_rows:
        return
    by_norm: dict[str, list[tuple[int, str, float, float, Point]]] = {}
    for tid, text, x, y in text_rows:
        raw = (text or "").strip()
        if not raw:
            continue
        if _LEVEL_RE.fullmatch(raw.replace(" ", "")):
            continue
        if all((c.isdigit() or c in ".+-") for c in raw):
            continue
        norm = " ".join(raw.split()).lower()
        by_norm.setdefault(norm, []).append(
            (int(tid), raw, float(x), float(y), Point(float(x), float(y)))
        )
    if not by_norm:
        return

    # Pre-fetch existing polygons; skip clusters whose label is already
    # inside a polygon (the regular labelling pass will bind to it).
    # When a label matches a `label_hints` rule we additionally require
    # the existing container to be *ontology-compatible* with the hint —
    # otherwise a 'GRASS' label sitting inside a site-boundary envelope
    # would suppress the cross-layer reconstruction.
    existing: list[tuple[BaseGeometry, str | None]] = []
    for blob, ontology in con.execute(
        "SELECT wkb, ontology FROM features WHERE geom_kind = 'polygon'"
    ).fetchall():
        try:
            g = shp_wkb.loads(bytes(blob))
        except Exception:
            continue
        if g.is_valid and not g.is_empty:
            existing.append((g, ontology))
    existing_polys: list[BaseGeometry] = [g for g, _ in existing]

    for norm in list(by_norm.keys()):
        labels = by_norm[norm]
        hint = onto.classify_label(norm)
        hint_ont = hint.ontology if hint else None
        # Estimate the cluster's spatial extent.
        xs = [p.x for *_r, p in labels]
        ys = [p.y for *_r, p in labels]
        cluster_extent = max(
            max(xs) - min(xs),
            max(ys) - min(ys),
            1.0,
        )
        # Maximum area for an existing polygon to count as "already
        # handles this cluster". Without this, an unhinted MACADAM label
        # inside a 2275 m² SiteBdy envelope would suppress its real
        # ~30 m² region. Use 50× the cluster bbox area as a generous cap.
        tight_area_max = max(50.0 * (cluster_extent ** 2), 1.0)

        already_handled = False
        for *_rest, pt in labels:
            for ep, eponto in existing:
                if not ep.contains(pt):
                    continue
                if hint_ont is not None:
                    # Hinted clusters: only ontology-compatible containers count.
                    if _ontology_compatible(eponto, hint_ont):
                        already_handled = True
                        break
                else:
                    # Unhinted clusters: only "tight" containers count;
                    # large enveloping polygons (site boundaries, etc.)
                    # don't suppress reconstruction of the real region.
                    if ep.area <= tight_area_max:
                        already_handled = True
                        break
            if already_handled:
                break
        if already_handled:
            del by_norm[norm]

    if not by_norm:
        return

    # Cap the work: process at most this many distinct label texts per
    # ingest, prioritising clusters with more occurrences (more likely
    # to be a labelled region rather than stray annotation).
    max_clusters = 200
    if len(by_norm) > max_clusters:
        sorted_norms = sorted(
            by_norm.keys(), key=lambda k: len(by_norm[k]), reverse=True,
        )
        by_norm = {k: by_norm[k] for k in sorted_norms[:max_clusters]}

    # Pre-fetch subtraction polygons once.
    subtract_geoms: list[BaseGeometry] = []
    for prefix in _LDP_SUBTRACT_PREFIXES:
        like = prefix.rstrip(".") + "%"
        for (blob,) in con.execute(
            """
            SELECT wkb FROM features
            WHERE geom_kind = 'polygon' AND ontology LIKE ?
            """,
            [like],
        ).fetchall():
            try:
                g = shp_wkb.loads(bytes(blob))
            except Exception:
                continue
            if g.is_valid and not g.is_empty and g.area > 0:
                subtract_geoms.append(g)

    for norm, labels in by_norm.items():
        hint = onto.classify_label(norm)
        if hint is not None:
            ontology_for_feature = hint.ontology
            confidence_for_feature = max(0.4, hint.confidence - 0.25)
            ontology_rule = "label-driven-polygonize"
            label_pattern = hint.rule
        else:
            # Geometry without vocabulary: emit a placeholder ontology so
            # the harness can see the polygon and (optionally) commit a
            # real ontology via `reclassify`.
            ontology_for_feature = "region.unclassified"
            confidence_for_feature = 0.35
            ontology_rule = "label-driven-polygonize-unclassified"
            label_pattern = None
        # Search bbox: union of label points expanded by max(extent, 5).
        # A tighter expansion than 2× keeps clusters from spilling into
        # neighbouring clusters' regions and producing duplicate rings.
        xs = [lab[2] for lab in labels]
        ys = [lab[3] for lab in labels]
        minx, maxx = min(xs), max(xs)
        miny, maxy = min(ys), max(ys)
        dx = max(maxx - minx, 1.0)
        dy = max(maxy - miny, 1.0)
        margin = max(max(dx, dy), 5.0)
        bx0, by0 = minx - margin, miny - margin
        bx1, by1 = maxx + margin, maxy + margin

        # Collect candidate boundary lines from any layer not in the
        # annotation/control blacklist.
        line_rows = con.execute(
            """
            SELECT layer, kind, wkb FROM entities
            WHERE kind IN ('LINE', 'LWPOLYLINE', 'POLYLINE')
              AND bbox_min_x <= ? AND bbox_max_x >= ?
              AND bbox_min_y <= ? AND bbox_max_y >= ?
            """,
            [bx1, bx0, by1, by0],
        ).fetchall()

        lines: list[BaseGeometry] = []
        layers_used: set[str] = set()
        for layer, kind, blob in line_rows:
            if not layer:
                continue
            lname = layer.lower()
            if any(s in lname for s in _LDP_LAYER_BLACKLIST_SUBSTRINGS):
                continue
            try:
                g = shp_wkb.loads(bytes(blob))
            except Exception:
                continue
            if g.is_empty:
                continue
            if isinstance(g, Polygon):
                lines.append(LineString(g.exterior.coords))
            else:
                lines.append(g)
            layers_used.add(layer)

        if len(lines) < 3 or len(lines) > 5000:
            continue

        # Try strict polygonize first; if no ring contains a label, retry
        # with a snap tolerance to bridge small gaps where line endpoints
        # don't quite meet (very common in surveys digitised by hand).
        # Tolerance is set to ~10 cm in real-world distance.
        tol = 0.1 / max(units_to_m, 1e-6)
        polys: list[BaseGeometry] = []
        used_snap = False
        try:
            merged = unary_union(lines)
            polys = list(polygonize([merged]))
        except Exception:
            polys = []

        def _any_contains(rings: list[BaseGeometry]) -> bool:
            for ring in rings:
                for _t, _r, _x, _y, p in labels:
                    if ring.contains(p):
                        return True
            return False

        if not _any_contains(polys):
            try:
                union0 = unary_union(lines)
                snapped = [snap(ln, union0, tol) for ln in lines]
                merged = unary_union(snapped)
                polys = list(polygonize([merged]))
                used_snap = True
            except Exception:
                continue

        if not polys:
            continue

        # For each label, pick the smallest containing ring.
        chosen_rings: dict[int, BaseGeometry] = {}
        for tid, _raw, _x, _y, pt in labels:
            containers = [p for p in polys if p.contains(pt)]
            if not containers:
                continue
            best = min(containers, key=lambda p: p.area)
            chosen_rings[id(best)] = best
        if not chosen_rings:
            continue

        # Suppress rings substantially identical to existing features
        # (including ones emitted earlier in this pass, so two label
        # clusters whose search bboxes overlap don't produce duplicates).
        # The test is symmetric — the new ring and the existing polygon
        # must each cover ≥95% of the other; this stops a small ring
        # being suppressed merely because it sits inside a much larger
        # site-boundary polygon.
        unique: list[BaseGeometry] = []
        for poly in chosen_rings.values():
            duplicate = False
            for ep in existing_polys:
                inter = poly.intersection(ep).area
                if (
                    inter >= 0.95 * poly.area
                    and inter >= 0.95 * ep.area
                ):
                    duplicate = True
                    break
            if not duplicate:
                unique.append(poly)
        if not unique:
            continue

        # Subtract inner built features and emit one feature per residual.
        for poly in unique:
            residual: BaseGeometry = poly
            for sg in subtract_geoms:
                if poly.intersects(sg):
                    try:
                        residual = residual.difference(sg)
                    except Exception:
                        continue
            if residual.is_empty or residual.area <= 0:
                continue

            if residual.geom_type == "MultiPolygon":
                parts = [p for p in residual.geoms if p.area > 0]
            elif residual.geom_type == "Polygon":
                parts = [residual]
            else:
                parts = [
                    p for p in getattr(residual, "geoms", [])
                    if p.geom_type == "Polygon" and p.area > 0
                ]

            for part in parts:
                area_du = float(part.area)
                area_m2 = area_du * units_to_m * units_to_m
                fid = _new_feature_id(con, ontology_for_feature, counters)
                conf = confidence_for_feature
                evidence = [{
                    "rule": ontology_rule,
                    "label_text": labels[0][1],
                    "label_pattern": label_pattern,
                    "source_lines": len(lines),
                    "layers_used": sorted(layers_used),
                    "snap_tolerance_du": tol if used_snap else 0.0,
                    "confidence": conf,
                }]
                con.execute(
                    """
                    INSERT INTO features VALUES
                    (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        fid, ontology_for_feature, None, None, "polygon",
                        bytes(part.wkb), area_du, area_m2,
                        None, None, None, None,
                        conf, json.dumps(evidence),
                    ],
                )
                con.execute(
                    "INSERT INTO ontology_log VALUES (?, ?, ?, ?, ?, ?)",
                    ["feature", fid, ontology_rule,
                     ontology_for_feature, conf, labels[0][1]],
                )
                # Track for cross-cluster duplicate suppression.
                existing_polys.append(part)


def _label_features_from_text(con, onto: Ontology) -> None:
    """Bind text labels to polygon features and write `feature_labels` rows.

    For each non-numeric label point:
      1. Find every polygon feature whose geometry contains the point.
      2. Sort them by area ascending — the *smallest* container is the
         most specific reference, so it gets ``relation='inside'`` with
         the highest score.
      3. Larger nested containers get ``relation='enclosing'`` with a
         lower score (kept so the resolver can offer alternatives).
      4. If no polygon contains the label, skip it (we may add a
         leader-line / nearest-neighbour pass later).

    Scoring also factors in *ontology compatibility* via the YAML
    ``label_hints``: a polygon whose ontology agrees with the label hint
    is boosted, a conflicting one is demoted.

    A polygon with **no** ontology that captures a strongly-hinted label
    is *promoted* to the hinted ontology (e.g. an unmapped polygon
    containing the text "Shed" becomes ``building.outbuilding``).

    The top-scoring label per feature is mirrored to ``features.name``
    for backwards compatibility with callers that read that column
    directly.
    """
    feat_rows = con.execute(
        """
        SELECT id, ontology, layer, area_du, wkb, name
        FROM features
        WHERE geom_kind = 'polygon'
        """
    ).fetchall()
    if not feat_rows:
        return
    text_rows = con.execute(
        "SELECT id, text, x, y, kind FROM texts"
    ).fetchall()
    if not text_rows:
        return

    # Build polygon list once.
    polys: list[tuple[str, str | None, str | None, float | None, BaseGeometry, str | None]] = []
    for fid, ontology, layer, area_du, blob, fname in feat_rows:
        try:
            g = shp_wkb.loads(bytes(blob))
        except Exception:
            continue
        if g.is_empty:
            continue
        polys.append((fid, ontology, layer, area_du, g, fname))

    # Filter labels: drop empty / numeric / level annotations.
    candidates: list[tuple[int, str, str, Point]] = []
    for tid, text, x, y in (
        (r[0], r[1], r[2], r[3]) for r in text_rows
    ):
        raw = (text or "").strip()
        if not raw:
            continue
        if _LEVEL_RE.fullmatch(raw.replace(" ", "")):
            continue
        if all((c.isdigit() or c in ".+-") for c in raw):
            continue
        norm = " ".join(raw.split()).lower()
        candidates.append((tid, raw, norm, Point(float(x), float(y))))
    if not candidates:
        return

    # Allocate label-row ids from the existing max + 1.
    next_lid_row = con.execute(
        "SELECT COALESCE(MAX(id), 0) FROM feature_labels"
    ).fetchone()
    next_lid = int(next_lid_row[0]) + 1 if next_lid_row else 1

    # Track best-scoring label per feature so we can mirror it to features.name.
    best_for_feature: dict[str, tuple[float, str]] = {}
    # Track ontology promotions so we apply them once (highest-conf hint wins).
    promote_for_feature: dict[str, tuple[float, str, str]] = {}

    nameable = ("landscape.", "building.", "site.", "region.")

    for tid, raw, norm, pt in candidates:
        # Find every polygon containing this point.
        containers: list[tuple[float, str, str | None]] = []
        for fid, ontology, layer, area_du, geom, _fname in polys:
            if geom.contains(pt):
                a = float(area_du) if area_du is not None else float(geom.area)
                containers.append((a, fid, ontology))
        if not containers:
            continue
        containers.sort(key=lambda r: r[0])  # smallest first

        hint = onto.classify_label(norm)

        for idx, (area, fid, fontology) in enumerate(containers):
            relation = "inside" if idx == 0 else "enclosing"
            base = 0.9 if idx == 0 else 0.5
            compat = 1.0
            if hint is not None:
                if not fontology:
                    # Unmapped polygon — hint is a strong signal.
                    compat = 1.1
                    # Schedule a promotion (smallest container, top hint).
                    if relation == "inside":
                        cur = promote_for_feature.get(fid)
                        if cur is None or hint.confidence > cur[0]:
                            promote_for_feature[fid] = (
                                hint.confidence, hint.ontology, hint.rule,
                            )
                elif _ontology_compatible(fontology, hint.ontology):
                    compat = 1.2
                else:
                    compat = 0.8
            score = min(1.0, base * compat)
            rule = (
                f"label-inside-smallest{'+hint' if hint else ''}"
                if relation == "inside"
                else f"label-enclosing{'+hint' if hint else ''}"
            )
            con.execute(
                "INSERT INTO feature_labels VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    next_lid, fid, tid, raw, norm,
                    relation, 0.0, float(score), rule,
                ],
            )
            next_lid += 1
            con.execute(
                "INSERT INTO ontology_log VALUES (?, ?, ?, ?, ?, ?)",
                ["feature", fid, rule, fontology, float(score), raw],
            )
            # Mirror the top-scoring label of nameable features to features.name.
            if relation == "inside" and (fontology or "").startswith(nameable):
                cur = best_for_feature.get(fid)
                if cur is None or score > cur[0]:
                    best_for_feature[fid] = (score, raw)

    # Apply ontology promotions for unmapped polygons that captured a hint.
    for fid, (conf, ont, rule_pat) in promote_for_feature.items():
        # Refresh feature ontology only if still NULL (other passes may have
        # filled it in the meantime; leave those alone).
        row = con.execute(
            "SELECT ontology FROM features WHERE id = ?", [fid]
        ).fetchone()
        if not row or row[0]:
            continue
        evidence = [{
            "rule": "label-hint",
            "label_pattern": rule_pat,
            "confidence": conf,
        }]
        con.execute(
            """
            UPDATE features
            SET ontology = ?, confidence = ?, evidence = ?
            WHERE id = ?
            """,
            [ont, float(conf), json.dumps(evidence), fid],
        )
        con.execute(
            "INSERT INTO ontology_log VALUES (?, ?, ?, ?, ?, ?)",
            ["feature", fid, "label-hint", ont, float(conf), rule_pat],
        )
        # Promoted polygons are nameable — mirror their inside-label too.
        if fid not in best_for_feature:
            row = con.execute(
                """
                SELECT text, confidence FROM feature_labels
                WHERE feature_id = ? AND relation = 'inside'
                ORDER BY confidence DESC
                LIMIT 1
                """,
                [fid],
            ).fetchone()
            if row:
                best_for_feature[fid] = (float(row[1] or 0.0), row[0])

    # Mirror best label → features.name.
    for fid, (_score, name) in best_for_feature.items():
        con.execute(
            "UPDATE features SET name = ? WHERE id = ? AND name IS NULL",
            [name, fid],
        )


# Mid-level ontology segments that represent fundamentally different
# families even when their parent matches.  Two ontologies whose
# second segment falls into different groups here are NOT compatible.
_INCOMPATIBLE_SECOND_SEGMENT_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"softscape"}),
    frozenset({"hardscape", "water"}),
)


def _second_segment_group(parts: list[str]) -> frozenset[str] | None:
    if len(parts) < 2:
        return None
    seg = parts[1]
    for group in _INCOMPATIBLE_SECOND_SEGMENT_GROUPS:
        if seg in group:
            return group
    return None


def _ontology_compatible(a: str | None, b: str | None) -> bool:
    """Two ontology strings are *compatible* if one is a prefix of the
    other, or they share their first dotted segment **and** don't sit on
    opposite sides of an incompatible mid-level split (the canonical
    case is ``landscape.softscape.*`` vs ``landscape.hardscape.*``).
    Sibling ontologies under a single parent stay compatible (e.g.
    ``building.footprint`` and ``building.outbuilding``).
    """
    if not a or not b:
        return False
    if a == b or a.startswith(b + ".") or b.startswith(a + "."):
        return True
    a_parts = a.split(".")
    b_parts = b.split(".")
    if a_parts[0] != b_parts[0]:
        return False
    ga = _second_segment_group(a_parts)
    gb = _second_segment_group(b_parts)
    if ga is not None and gb is not None and ga != gb:
        return False
    return True


def _drop_unpromoted_pending_features(con) -> None:
    """Remove polygons emitted as pending (unmapped layer + no label hint).

    Pending rows whose ontology stayed NULL after the labelling pass would
    otherwise pollute ``features_list`` with anonymous polygons.  We delete
    them and any related rows in ``feature_labels`` / ``ontology_log``.
    """
    pending = con.execute(
        """
        SELECT id FROM features
        WHERE ontology IS NULL
        """
    ).fetchall()
    if not pending:
        return
    ids = [r[0] for r in pending]
    placeholders = ", ".join(["?"] * len(ids))
    con.execute(
        f"DELETE FROM feature_labels WHERE feature_id IN ({placeholders})",
        ids,
    )
    con.execute(
        f"DELETE FROM ontology_log WHERE target_id IN ({placeholders})",
        ids,
    )
    con.execute(
        f"DELETE FROM features WHERE id IN ({placeholders})",
        ids,
    )


def _dedupe_tree_features(con) -> None:
    """Collapse tree trunk + canopy duplicates so one tree = one feature.

    A trunk (``geom_kind='point'``) inside a canopy (``geom_kind='polygon'``)
    on the ``landscape.softscape.tree`` ontology represents the same tree.
    We keep the canopy (it carries area + spread information) and merge the
    trunk's evidence into it, then delete the trunk row.

    A trunk is also dropped when it's effectively co-located with another
    trunk (within 5% of the smaller bounding extent) — this handles the
    common ``TreeTrunk`` block + ``Tree`` text label both rendering as
    points on top of each other.
    """
    rows = con.execute(
        """
        SELECT id, geom_kind, wkb, evidence, layer
        FROM features
        WHERE ontology = 'landscape.softscape.tree'
        """
    ).fetchall()
    if not rows:
        return
    polygons: list[tuple[str, BaseGeometry, str | None]] = []
    points: list[tuple[str, BaseGeometry, str | None]] = []
    for fid, kind, blob, _ev, layer in rows:
        try:
            g = shp_wkb.loads(bytes(blob))
        except Exception:
            continue
        if kind == "polygon":
            polygons.append((fid, g, layer))
        elif kind == "point":
            points.append((fid, g, layer))

    to_delete: set[str] = set()

    # 1. Trunks inside canopies -> drop trunk, merge evidence.
    for trunk_id, trunk_g, trunk_layer in points:
        if trunk_id in to_delete:
            continue
        for poly_id, poly_g, _ in polygons:
            if poly_g.contains(trunk_g) or poly_g.distance(trunk_g) < 1e-6:
                _merge_evidence(con, dst=poly_id, src=trunk_id, rule="trunk-in-canopy")
                to_delete.add(trunk_id)
                break

    # 2. Co-located point duplicates (within tolerance).
    remaining = [p for p in points if p[0] not in to_delete]
    for i, (a_id, a_g, _) in enumerate(remaining):
        if a_id in to_delete:
            continue
        for b_id, b_g, _ in remaining[i + 1:]:
            if b_id in to_delete:
                continue
            if a_g.distance(b_g) < 0.25:  # 25cm in metric drawings; tweak per project
                _merge_evidence(con, dst=a_id, src=b_id, rule="colocated-points")
                to_delete.add(b_id)

    if to_delete:
        # DuckDB params for IN list
        placeholders = ",".join(["?"] * len(to_delete))
        con.execute(
            f"DELETE FROM features WHERE id IN ({placeholders})",
            list(to_delete),
        )
        con.execute(
            f"DELETE FROM ontology_log WHERE target_id IN ({placeholders})",
            list(to_delete),
        )


def _merge_evidence(con, *, dst: str, src: str, rule: str) -> None:
    """Append the source feature's evidence to the destination feature's."""
    row_dst = con.execute(
        "SELECT evidence FROM features WHERE id = ?", [dst]
    ).fetchone()
    row_src = con.execute(
        "SELECT evidence FROM features WHERE id = ?", [src]
    ).fetchone()
    if not row_dst or not row_src:
        return
    try:
        ev_dst = json.loads(row_dst[0] or "[]")
        ev_src = json.loads(row_src[0] or "[]")
    except json.JSONDecodeError:
        return
    for e in ev_src:
        e = dict(e)
        e["merged_from"] = src
        e["merge_rule"] = rule
        ev_dst.append(e)
    con.execute(
        "UPDATE features SET evidence = ? WHERE id = ?",
        [json.dumps(ev_dst), dst],
    )


def _update_extents_from_entities(con) -> None:
    """Header EXTMIN/EXTMAX are often stale (1e+20).  Recompute from
    the geometry we actually loaded."""
    row = con.execute(
        """
        SELECT min(bbox_min_x), min(bbox_min_y), min(z_min),
               max(bbox_max_x), max(bbox_max_y), max(z_max)
        FROM entities
        """
    ).fetchone()
    if not row or row[0] is None:
        return
    con.execute(
        """
        UPDATE drawing
        SET ext_min_x = ?, ext_min_y = ?, ext_min_z = ?,
            ext_max_x = ?, ext_max_y = ?, ext_max_z = ?
        WHERE id = 1
        """,
        [
            float(row[0]), float(row[1]),
            float(row[2]) if row[2] is not None else 0.0,
            float(row[3]), float(row[4]),
            float(row[5]) if row[5] is not None else 0.0,
        ],
    )
