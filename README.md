# cadq — Semantic query for DWG/DXF drawings

A CLI + MCP server that turns CAD drawings (DWG via DXF) into a queryable,
semantically enriched index, so AI harnesses (Copilot, Claude Desktop, Cursor)
can answer questions like:

- *Where is the highest point on the drawing?*
- *How big is the lawned area?*
- *What is the area of the Shed?* (resolves the label → the polygon it sits in)
- *What is the boundary of the driveway?*
- *How many trees are on this site?*
- *What's the open garden area once the building and driveway are removed?*

## Pipeline

```
DWG ──► DXF ──► ezdxf parse ──► DuckDB index ──► CLI/MCP tools ──► AI harness
              (ODA converter)   (+ rule-based ontology mapping
                                  + topology / dedup / labels)
```

The cache is a single DuckDB file written next to the source drawing. All
queries read from the cache so they're fast and deterministic — every
numeric answer is traceable back to the original DXF entity handles via
each feature's `evidence` field.

## Install

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev,mcp]"
```

`.dxf` input works out of the box. `.dwg` input needs the free
[ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter)
— see [ODA setup](#oda-file-converter-setup) below.

## Quickstart

```powershell
cadq ingest .\samples\site.dxf
cadq info
cadq layers list
cadq features list --type landscape.softscape.lawn
cadq area --feature lawn-1
cadq boundary --feature driveway-1 --format geojson
cadq elevation max
cadq trees                           # one-line tree count
cadq garden                          # derive open-ground area
cadq resolve "Shed"                  # subject → best feature id
```

`cadq ingest` remembers the resulting cache path in your user config, so
subsequent commands work from any directory without `--cache`. Pass
`--cache <path>` (or set `CADQ_CACHE` for the MCP server) to override.

## CLI surface

### Core ingest / inspection

| Command                                              | Purpose                                  |
| ---------------------------------------------------- | ---------------------------------------- |
| `cadq ingest <file>`                                 | Parse + build `.cadqcache` (DuckDB)      |
| `cadq info`                                          | Drawing metadata, units, extents         |
| `cadq layers list [--filter ...]`                    | All layers + ontology mapping            |
| `cadq features list [--type ...] [--layer ...] [--geom-kind ...]` | Semantic features        |
| `cadq feature <id>`                                  | Full feature record + evidence           |
| `cadq area --feature <id>`                           | Area in drawing units (+ m²)             |
| `cadq boundary --feature <id> --format wkt\|geojson` | Boundary geometry                        |
| `cadq explain <layer\|feature_id>`                   | Why was this classified as X             |

### Spatial queries

| Command                                              | Purpose                                  |
| ---------------------------------------------------- | ---------------------------------------- |
| `cadq elevation max\|min`                            | Highest / lowest elevation sample        |
| `cadq elevation at <x> <y>`                          | IDW elevation at a point                 |
| `cadq elevation profile <x1> <y1> <x2> <y2>`         | Sampled profile + min/max/grade          |
| `cadq nearest --to <id> [--type ...] [--limit N]`    | Nearest features by distance             |
| `cadq topology adjacent --to <id>`                   | Features that touch / overlap            |
| `cadq label search '<glob>'`                         | Search drawing text (returns containing feature) |
| `cadq resolve "<subject>"`                           | Resolve a name ("the Shed") to ranked feature ids |
| `cadq plan "<question>"`                             | Suggest a tool sequence (no execution)   |

### Domain shortcuts

| Command                                              | Purpose                                  |
| ---------------------------------------------------- | ---------------------------------------- |
| `cadq trees`                                         | Count unique trees (after trunk-in-canopy de-dup) |
| `cadq garden [--subtract-hedges] [--subtract-canopies] [--subtract <prefix>] [--with-geometry]` | Derive open-ground area from `site.boundary` minus built features |

### ODA File Converter

| Command                                              | Purpose                                  |
| ---------------------------------------------------- | ---------------------------------------- |
| `cadq oda status`                                    | Detection report (env / config / PATH / auto) |
| `cadq oda where`                                     | Print resolved path; non-zero exit if missing |
| `cadq oda install`                                   | Print steps + open the download page     |
| `cadq oda set-path <full path>`                      | Persist a custom converter path          |
| `cadq oda clear`                                     | Forget the persisted path                |
| `cadq oda convert <file.dwg> [-o out.dxf]`           | One-shot DWG → DXF                       |

## What gets recognised

cadq's default rule pack maps both dash-style (`L-PLNT-TREE`) and
PascalCase (`TreeSpread`, `LevelsSpot`, `AssumedBoundary`) layer names —
the classifier inserts word breaks at case transitions before matching.
Common ontologies:

- `landscape.softscape.{lawn, planting, tree, shrub, hedge}`
- `landscape.hardscape.{driveway, path, patio, road, step, fence}`
- `landscape.water`
- `building.{footprint, roof, wall, opening}`
- `site.boundary`
- `survey.{contour.major, contour.minor, surface, spot_elevation, bank}`
- `services.{drainage, drainage.manhole, drainage.gully, street_furniture}`
- `annotation.{text, grid, north_arrow, scale_bar}`

Per-project overrides via `cadq ingest --rules my-rules.yaml`. See
[`rules/layers.default.yaml`](rules/layers.default.yaml) for the full
default pack and the YAML format.

## Pipeline passes

After parsing the DXF with `ezdxf`, ingest runs these passes in order:

1. **Layer + block classification** against the rule pack.
2. **Polygon features** from closed polylines (unmapped polygons are
   emitted as *pending* so the labelling pass can promote them).
3. **Hatch features** (with hatch-pattern hints).
4. **Block insert features** (point geometry: trees, manholes, etc.).
5. **Polygonize pass** — recover regions from open edge-line networks
   on the *same* layer (e.g. a driveway drawn as four lines instead of
   a closed polyline).
6. **Line features** for contours, boundaries, roof lines.
7. **Spot elevations** from text + block attributes (`RL 12.34`, `FFL`,
   `IL`, `+`/`-` levels).
8. **Label-driven cross-layer polygonize** — for **every** non-numeric
   text label not already inside a tight polygon, collect every
   line/polyline within the label cluster's bbox *regardless of layer*,
   run `unary_union → polygonize` (with a 0.1 drawing-unit `snap` fallback
   to bridge tiny endpoint gaps), and emit the smallest containing ring
   as a feature. Inner buildings / hardscape / water are subtracted
   automatically. Labels matching a `label_hints` rule get the hinted
   ontology; labels the YAML doesn't know get the placeholder ontology
   `region.unclassified` (with `evidence.rule = 'label-driven-polygonize-unclassified'`)
   so the AI harness can still find the polygon and either accept it or
   call `reclassify` to commit a real ontology.
9. **Label binding** — every text label is bound to *all* polygons that
   contain it, ranked by smallest-enclosing-first and scored against
   ontology hints. Bindings are stored in the `feature_labels` table.
   The top-scoring inside-label is mirrored to `features.name`. Polygons
   on unmapped layers that capture a strongly-hinted label (e.g. a polygon
   labelled `Pond`) are *promoted* to the hinted ontology
   (`landscape.water`); unpromoted pending polygons are dropped.
10. **Tree de-duplication** — trunk point inside canopy polygon is
    collapsed; canopy wins, evidence is merged with `merge_rule:
    trunk-in-canopy`.

Every classification is logged to `ontology_log` so `cadq explain` can
show you *why*.

## Label ↔ feature resolution

"What is the area of the Shed?" doesn't translate to a single SQL query —
the word *Shed* is text on an annotation layer, while the answer lives in
a polygon on a building layer. cadq closes that gap with three signals
working together:

- **Smallest enclosing polygon.** When a label sits inside multiple
  nested polygons (site ⊃ building ⊃ outbuilding), the *smallest*
  container wins because it's the most specific reference. Larger
  enclosing polygons are kept as alternatives.
- **Ontology hints** (`label_hints` in `rules/layers.default.yaml`):
  *Shed* → `building.outbuilding`, *Lawn* → `landscape.softscape.lawn`,
  *Pond* → `landscape.water`, etc. A binding whose polygon ontology agrees
  with the hint is boosted; conflicting ones are demoted.
- **Promotion of unmapped polygons.** A closed polygon on an unrecognised
  layer that captures a strongly-hinted label is promoted to the hinted
  ontology with `evidence.rule = 'label-hint'` — useful for surveys whose
  layer naming doesn't match any default rule.
- **Label-driven cross-layer polygonize.** When the boundary of a region
  (e.g. grass / patio / pond) is composed of edges from *different*
  layers — conifer hedge on one side, paved edge on another, building
  wall on a third — the per-layer polygonize pass can't see it. The
  cross-layer pass takes every line/polyline near the label, runs
  `unary_union → polygonize` (with a 0.1 drawing-unit snap fallback for
  surveys with tiny gaps between endpoints), keeps the smallest ring
  containing the label, and subtracts any inner built features. The
  resulting feature carries `evidence.rule = 'label-driven-polygonize'`
  and lists every layer that contributed in `evidence.layers_used`.
- **Unknown vocabulary** is *not* a hard requirement. The cross-layer
  pass runs for every non-numeric label, so a word the YAML doesn't
  know (e.g. `MACADAM`, `DECKING`, `COBBLES`) still produces a polygon
  — just with the placeholder ontology `region.unclassified`. The AI
  harness can:
  - call `resolve_subject(query, ontology_hint="landscape.hardscape.road")`
    to bias scoring with an LLM-inferred ontology without editing the
    YAML, or
  - call `reclassify_feature(feature_id, ontology, confidence, note)`
    to commit a stable ontology to the polygon (the previous
    classification is preserved in `evidence` and `ontology_log`).
  - use `labels_unbound` to enumerate texts that aren't inside any
    polygon — useful for sweeping a drawing's vocabulary up front.

The `cadq resolve <query>` command (and `resolve_subject_tool` MCP tool)
turns this into a one-shot lookup:

```powershell
cadq resolve "Shed"
# {
#   "matches": [
#     { "feature_id": "outbuilding-3", "score": 0.95,
#       "match_kind": "exact_label", "area_m2": 12.4, ... }
#   ],
#   "best": "outbuilding-3",
#   "ambiguous": false
# }
# then:
cadq area --feature outbuilding-3
```

When the top two candidates score within 10% of each other the response
sets `ambiguous: true` so the AI harness asks the user to disambiguate
instead of silently picking. `cadq label search` also returns each
label's `containing_feature` so single-call "area of the thing labelled
X" workflows are possible without the resolver.

## MCP server

```powershell
cadq-mcp
```

Exposes the CLI surface as MCP tools so Copilot / Claude / Cursor can
call them. Sample registration for an MCP harness:

```json
{
  "mcpServers": {
    "cadq": { "command": "cadq-mcp", "env": { "CADQ_CACHE": "" } }
  }
}
```

A reusable Agent Skill is shipped under [`skills/cadq/`](skills/cadq/) —
SKILL.md, ontology + workflow references, and a self-verifying quickstart
script. Drop the folder into any agent that supports the
[Agent Skills spec](https://agentskills.io/specification).

## ODA File Converter setup

DWG is a proprietary binary format; cadq shells out to the free ODA
converter (which is licensed separately and isn't bundled). DXF inputs
need none of this.

```powershell
cadq oda install      # opens the download page + prints steps
# 1. Sign in / register a free ODA account
# 2. Download the Windows 64-bit installer
# 3. Run it, accept the licence
cadq oda status       # confirms detection (auto-finds versioned folders)
```

Resolution order (first hit wins):
1. `ODA_FILE_CONVERTER` environment variable
2. User config (`%APPDATA%\cadq\config.json`, written by `cadq oda set-path`)
3. `ODAFileConverter` on `PATH`
4. Auto-detection in `Program Files\ODA\…` and
   `Program Files\ODAFileConverter*` (versioned folders)

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

The smoke suite builds an in-memory DXF (lawn, driveway-by-edge-lines,
contours, RL spot levels, tree trunk inside canopy, manhole, site
boundary, a building polygon labelled "SHED" nested inside the site, a
`Pond`-labelled polygon on an unmapped layer, a `GRASS` region whose
boundary is split across three different layers, and a cross-layer
`MACADAM` region using vocabulary the YAML doesn't know) and exercises
the full pipeline end-to-end. **33 tests** cover classification,
polygonize (per-layer and cross-layer for both known and unknown
vocabulary), label binding (smallest-enclosing, ontology hints, label-
hint promotion), unbound-label discovery, subject resolution with
caller-supplied ontology hints, feature reclassification, tree de-dup,
garden derivation, elevation queries, topology, plan/explain, and
PascalCase + survey-style layer recognition.

## Status

The MVP described in the original brainstorm is complete:

- ✅ Ingest, ontology rules, polygonize, line features, spot levels.
- ✅ CLI + MCP for info / features / area / boundary / elevation /
  nearest / topology / labels / plan / explain.
- ✅ DWG support via ODA File Converter, with first-class management
  commands (`cadq oda …`).
- ✅ Domain shortcuts (`cadq trees`, `cadq garden`).
- ✅ PascalCase / UK-survey layer vocabulary.
- ✅ Tree de-duplication.

Roadmap (`# TODO` markers in code):

- TIN-based `elevation profile` (currently IDW).
- Polygonize closed wall networks into a building footprint.
- Xref resolution.
- Paper-space layout ingest.
- Leader / multileader → feature binding (currently only point-in-polygon).
- Embedding-based fallback for free-form subject queries.
