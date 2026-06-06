"""Compute plant-cover area (shrubs + hedges + trees) without double-counting."""
import duckdb
from itertools import combinations
from shapely import wkb as shp_wkb
from shapely.ops import unary_union

CACHE = r"D:\CAD\2880.01-19bVicarageLane-Farnham-SiteSurvey.dwg.cadqcache"
con = duckdb.connect(CACHE, read_only=True)
rows = con.execute(
    """
    SELECT id, ontology, area_m2, wkb FROM features
    WHERE geom_kind = 'polygon'
      AND ontology IN (
        'landscape.softscape.hedge',
        'landscape.softscape.shrub',
        'landscape.softscape.tree'
      )
    """
).fetchall()

by_cat: dict[str, list[tuple[str, float]]] = {}
geoms = []
for fid, onto, area_m2, blob in rows:
    cat = onto.split(".")[-1]
    by_cat.setdefault(cat, []).append((fid, area_m2))
    g = shp_wkb.loads(bytes(blob))
    if g.is_valid and not g.is_empty:
        geoms.append(g)

print("Per-category sums (m²):")
for cat in ("shrub", "hedge", "tree"):
    items = by_cat.get(cat, [])
    print(f"  {cat:6s} {len(items):2d} feature(s)  sum = {sum(a for _, a in items):7.2f}")

total_sum = sum(a for items in by_cat.values() for _, a in items)
union = unary_union(geoms)
overlap_total = 0.0
for a, b in combinations(geoms, 2):
    if a.intersects(b):
        overlap_total += a.intersection(b).area

print()
print(f"Naive sum (with double-counting):       {total_sum:7.2f} m²")
print(f"Unioned area (no double-counting):      {union.area:7.2f} m²")
print(f"Pairwise overlap removed:               {overlap_total:7.2f} m²")
