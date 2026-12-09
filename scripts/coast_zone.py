#!/usr/bin/env python3
"""
گہرائی صرف ساحل سے سو کلومیٹر تک (فش گیٹر، منظور شدہ): GEBCO کی خشکی کے گرد بفر بنا کر
رنگین پٹے اور لکیریں اسی میں کاٹے جاتے ہیں، تاکہ باہر کی حد ایک صاف لکیر ہو اور پیکوں کے
خانوں کی وجہ سے ٹکڑے نہ بنیں۔
استعمال: coast_zone.py bands.geojsons contours.geojsons out_fill.geojsons out_lines.geojsons
"""
import json, sys
from shapely.geometry import box, shape, mapping
from shapely.ops import unary_union

BANDS, LINES, OUT_FILL, OUT_LINES = sys.argv[1:5]
# تقریباً سو کلومیٹر (25 درجے عرض پر): ڈگری میں
KM100 = 0.93

def features(path):
    """GeoJSONSeq: ہر سطر ایک فیچر (شروع میں RS نشان ہو سکتا ہے)"""
    for line in open(path):
        line = line.strip().lstrip("\x1e").strip()
        if line:
            yield json.loads(line)


land, sea = [], []
for f in features(BANDS):
    g = shape(f["geometry"])
    if not g.is_valid:
        g = g.buffer(0)
    p = f["properties"]
    if p["dmax"] <= 0:          # خشکی کا پٹا (dmin/dmax منفی)
        land.append(g)
    else:
        sea.append((g, p))

data_bounds = unary_union(land + [g for g, _ in sea]).bounds
# صرف بڑی خشکی (ساحل): چھوٹے جزیرے (جیسے استولا) حد کی بنیاد نہیں، ورنہ ان کے گرد گول دائرہ بنتا ہے
def parts(g):
    return list(g.geoms) if hasattr(g, "geoms") else [g]
all_land = [p for g in land for p in parts(g)]
MIN_LAND = 0.5  # مربع ڈگری
main_land = [p for p in all_land if p.area >= MIN_LAND] or all_land
coast = unary_union(main_land).simplify(0.01)
zone = coast.buffer(KM100, resolution=16).difference(unary_union(all_land).buffer(0)).simplify(0.005)
print(f"zone area {zone.area:.2f} deg2, land parts {len(land)}", flush=True)

with open(OUT_FILL, "w") as out:
    n = 0
    for g, p in sea:
        c = g.intersection(zone)
        if c.is_empty:
            continue
        out.write(json.dumps({"type": "Feature", "properties": {"dmin": max(0, p["dmin"]), "dmax": min(p["dmax"], 10000)},
                              "geometry": mapping(c)}) + "\n")
        n += 1
print(f"fill bands {n}", flush=True)

with open(OUT_LINES, "w") as out:
    n = 0
    for f in features(LINES):
        c = shape(f["geometry"]).intersection(zone)
        if c.is_empty:
            continue
        out.write(json.dumps({"type": "Feature", "properties": f["properties"], "geometry": mapping(c)}) + "\n")
        n += 1
    # باہر کی حد: سو کلومیٹر کی صاف لکیر (گہرائی -1 = حد)
    # صرف سمندر والا حصہ: خشکی پر اور ڈیٹا کی حد سے باہر والا ٹکڑا نہیں
    x0, y0, x1, y1 = data_bounds
    inside = box(x0 + 0.02, y0 + 0.02, x1 - 0.02, y1 - 0.02)
    edge = coast.buffer(KM100, resolution=16).simplify(0.005).boundary.intersection(inside).difference(coast.buffer(0.02))
    if not edge.is_empty:
        out.write(json.dumps({"type": "Feature", "properties": {"depth": -1}, "geometry": mapping(edge)}) + "\n")
print(f"lines {n} + edge", flush=True)
