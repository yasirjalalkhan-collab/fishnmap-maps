#!/usr/bin/env python3
"""
Satellite map: keep our new imagery on land only, make the sea transparent.

Why: the Sentinel-2 mosaic shows deep sea as near-black squares with straight seams,
which spoil the map. With the sea transparent, the app's previous satellite map shows
there instead (the app draws ours on top of it). Nothing in the app changes.

Land = OpenStreetMap land polygons (© OpenStreetMap contributors, ODbL), widened by
BUFFER_M metres into the sea so the shore, beaches and narrow creeks keep our imagery.
Tiles that are fully sea are dropped, tiles fully on land are kept byte for byte,
coast tiles get a soft-edged alpha mask and are saved again as WebP.

Edges: where our imagery ends on land (the straight edges of each area, and small holes
where no clear scene was found) the alpha fades out over FEATHER_M metres, so the old map
underneath blends in instead of showing a hard box. The fade is worked out once on a
zoom-12 grid of where our data exists (from the area's base file) and used for every zoom.

Usage:
  landmask.py land   land-polygons-split-4326.zip  out/coast-land.geojson
  landmask.py mask   in.pmtiles  coast-land.geojson  out.pmtiles  [coverage-from.pmtiles]
  landmask.py preview before.pmtiles after.pmtiles out.jpg
"""
import io, json, math, sys, urllib.request
from multiprocessing import Pool

import numpy as np
from PIL import Image, ImageFilter

COAST_BBOX = (61.0, 23.0, 68.8, 26.6)   # lon0, lat0, lon1, lat1: whole Pakistan coast
BUFFER_M = 150                           # widen land into the sea (ground metres)
FEATHER_M = 2500                         # soft edge where our imagery ends on land
CZ = 12                                  # zoom of the coverage grid
R = 6378137.0


def merc(lon, lat):
    x = np.radians(lon) * R
    y = np.log(np.tan(np.pi / 4 + np.radians(lat) / 2)) * R
    return x, y


def tile_bounds(z, x, y):
    n = 2 ** z
    size = 2 * math.pi * R / n
    x0 = -math.pi * R + x * size
    y1 = math.pi * R - y * size
    return x0, y1 - size, x0 + size, y1


# ---------------------------------------------------------------- land
def cmd_land(zip_path, out):
    import pyogrio
    from shapely import from_wkb
    meta, _, geoms, _ = pyogrio.raw.read(f"/vsizip/{zip_path}/land-polygons-split-4326/land_polygons.shp",
                                          bbox=COAST_BBOX, read_geometry=True)
    feats = []
    for g in from_wkb(geoms):
        if g is not None and not g.is_empty:
            feats.append({"type": "Feature", "properties": {}, "geometry": json.loads(__import__("shapely").to_geojson(g))})
    json.dump({"type": "FeatureCollection", "features": feats}, open(out, "w"))
    print("land parts:", len(feats))


# ---------------------------------------------------------------- coverage / feather
def build_feather(cov_src, out_npy):
    """0..1 factor on a zoom-12 pixel grid: 0 where we have no data, rising to 1 FEATHER_M inside."""
    from scipy.ndimage import distance_transform_edt
    from pmtiles.reader import Reader, MmapSource
    with open(cov_src, "rb") as f:
        rd = Reader(MmapSource(f))
        h = rd.header()
        n = 2 ** CZ
        tx = lambda lon: int((lon + 180) / 360 * n)
        ty = lambda lat: int((1 - math.log(math.tan(math.radians(lat)) + 1 / math.cos(math.radians(lat))) / math.pi) / 2 * n)
        x0, x1 = tx(h["min_lon_e7"] / 1e7) - 1, tx(h["max_lon_e7"] / 1e7) + 1
        y0, y1 = ty(h["max_lat_e7"] / 1e7) - 1, ty(h["min_lat_e7"] / 1e7) + 1
        cov = np.zeros(((y1 - y0 + 1) * 256, (x1 - x0 + 1) * 256), np.uint8)
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                d = rd.get(CZ, x, y)
                if d:
                    a = np.asarray(Image.open(io.BytesIO(d)).convert("RGBA").resize((256, 256)))
                    # no data = transparent, or pure black fill
                    ok = (a[:, :, 3] > 0) & (a[:, :, :3].max(axis=2) > 3)
                    cov[(y - y0) * 256:(y - y0 + 1) * 256, (x - x0) * 256:(x - x0 + 1) * 256] = ok
    lat_mid = (h["min_lat_e7"] + h["max_lat_e7"]) / 2e7
    m_per_px = 2 * math.pi * R * math.cos(math.radians(lat_mid)) / (n * 256)
    dist = distance_transform_edt(cov) * m_per_px
    t = np.clip(dist / FEATHER_M, 0, 1)
    f = (t * t * (3 - 2 * t)).astype(np.float32)            # smooth ramp
    np.save(out_npy, f)
    json.dump({"x0": x0 * 256, "y0": y0 * 256}, open(out_npy + ".json", "w"))
    print("feather grid", f.shape, "m/px", round(m_per_px, 1), "covered", round(float(cov.mean()), 3))


def feather_at(z, x, y, w, h):
    from scipy.ndimage import map_coordinates
    f, o = G.get("feather"), G.get("forigin")
    if f is None:
        return None
    s = 2.0 ** (z - CZ)
    xs = (x * w + np.arange(w) + 0.5) * (256 / w) / s - o["x0"] - 0.5
    ys = (y * h + np.arange(h) + 0.5) * (256 / h) / s - o["y0"] - 0.5
    yy, xx = np.meshgrid(ys, xs, indexing="ij")
    return map_coordinates(f, [yy, xx], order=1, mode="constant", cval=0.0)


# ---------------------------------------------------------------- mask
G = {}


def init(land_path, feather_npy=None):
    if feather_npy:
        G["feather"] = np.load(feather_npy)
        G["forigin"] = json.load(open(feather_npy + ".json"))
    import shapely
    from shapely import STRtree, prepare
    from shapely.geometry import shape
    parts = [shape(f["geometry"]) for f in json.load(open(land_path))["features"]]
    parts = [shapely.transform(p, lambda c: np.column_stack(merc(c[:, 0], c[:, 1]))) for p in parts]
    # metres on the ground -> mercator units at ~25° N
    buf = BUFFER_M / math.cos(math.radians(25))
    land = shapely.unary_union([p.buffer(buf, quad_segs=4) for p in parts])
    pieces = list(land.geoms) if hasattr(land, "geoms") else [land]
    for p in pieces:
        prepare(p)
    G["pieces"] = pieces
    G["tree"] = STRtree(pieces)


def mask_tile(item):
    import shapely
    from shapely.geometry import box
    from rasterio.features import rasterize
    from rasterio.transform import from_bounds
    (z, x, y), data = item
    b = tile_bounds(z, x, y)
    tb = box(*b)
    hits = [G["pieces"][i] for i in G["tree"].query(tb)]
    if not hits:
        return (z, x, y), None                      # all sea: drop
    img = Image.open(io.BytesIO(data))
    w, h = img.size
    fe = feather_at(z, x, y, w, h)
    full_land = any(p.contains(tb) for p in hits)
    if full_land and (fe is None or fe.min() >= 0.999):
        return (z, x, y), data                      # all land, away from edges: keep as it is
    if full_land:
        m = np.ones((h, w), np.float32)
    else:
        inter = shapely.unary_union([p.intersection(tb) for p in hits])
        if inter.is_empty:
            return (z, x, y), None
        m = rasterize([(inter, 255)], out_shape=(h, w), transform=from_bounds(*b, w, h), fill=0, dtype="uint8")
        m = np.asarray(Image.fromarray(m).filter(ImageFilter.GaussianBlur(1.2)), dtype=np.float32) / 255.0
    if fe is not None:
        m = m * fe
    img = img.convert("RGBA")
    arr = np.asarray(img).copy()
    arr[:, :, 3] = (arr[:, :, 3].astype(np.float32) * m).astype(np.uint8)
    if arr[:, :, 3].max() == 0:
        return (z, x, y), None
    buf = io.BytesIO()
    Image.fromarray(arr, "RGBA").save(buf, "WEBP", quality=82, method=4)
    return (z, x, y), buf.getvalue()


def cmd_mask(src, land_path, dst, cov_src=None):
    from pmtiles.reader import Reader, MmapSource, all_tiles
    from pmtiles.writer import Writer
    from pmtiles.tile import zxy_to_tileid, TileType
    with open(src, "rb") as f:
        rd = Reader(MmapSource(f))
        header, metadata = rd.header(), rd.metadata()
        assert header["tile_type"] == TileType.WEBP, header["tile_type"]
        items = list(all_tiles(rd.get_bytes))
    items.sort(key=lambda it: zxy_to_tileid(*it[0]))
    kept = dropped = changed = 0
    fnpy = None
    if cov_src:
        fnpy = dst + ".feather.npy"
        build_feather(cov_src, fnpy)
    with open(dst, "wb") as out, Pool(initializer=init, initargs=(land_path, fnpy)) as pool:
        w = Writer(out)
        for (zxy, data), (_, orig) in zip(pool.imap(mask_tile, items, chunksize=64), items):
            if data is None:
                dropped += 1
                continue
            kept += 1
            changed += data != orig
            w.write_tile(zxy_to_tileid(*zxy), data)
        metadata = dict(metadata)
        metadata["attribution"] = (metadata.get("attribution", "") +
                                   " Sea mask: © OpenStreetMap contributors (ODbL).").strip()
        w.finalize(header, metadata)
    print(json.dumps({"file": dst, "tiles_in": len(items), "kept": kept, "coast_tiles_masked": changed,
                      "sea_tiles_dropped": dropped}))


# ---------------------------------------------------------------- preview
EOX = "https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless_3857/default/g/{z}/{y}/{x}.jpg"


def mosaic(path, z, rng):
    from pmtiles.reader import Reader, MmapSource
    x0, x1, y0, y1 = rng
    W, H = (x1 - x0 + 1) * 256, (y1 - y0 + 1) * 256
    canvas = Image.new("RGB", (W, H), (20, 40, 70))
    with open(path, "rb") as f:
        rd = Reader(MmapSource(f))
        for ty in range(y0, y1 + 1):
            for tx in range(x0, x1 + 1):
                try:
                    with urllib.request.urlopen(EOX.format(z=z, x=tx, y=ty), timeout=30) as r:
                        canvas.paste(Image.open(io.BytesIO(r.read())).convert("RGB").resize((256, 256)),
                                     ((tx - x0) * 256, (ty - y0) * 256))
                except Exception:
                    pass
                d = rd.get(z, tx, ty)
                if d:
                    t = Image.open(io.BytesIO(d)).convert("RGBA").resize((256, 256))
                    canvas.paste(t, ((tx - x0) * 256, (ty - y0) * 256), t)
    return canvas


def cmd_preview(before, after, out):
    from pmtiles.reader import Reader, MmapSource
    with open(before, "rb") as f:
        h = Reader(MmapSource(f)).header()
    lon0, lat0, lon1, lat1 = (h["min_lon_e7"] / 1e7, h["min_lat_e7"] / 1e7, h["max_lon_e7"] / 1e7, h["max_lat_e7"] / 1e7)
    for z in (11, 10, 9, 8):
        n = 2 ** z
        tx = lambda lon: int((lon + 180) / 360 * n)
        ty = lambda lat: int((1 - math.log(math.tan(math.radians(lat)) + 1 / math.cos(math.radians(lat))) / math.pi) / 2 * n)
        rng = (tx(lon0), tx(lon1), ty(lat1), ty(lat0))
        if (rng[1] - rng[0] + 1) * (rng[3] - rng[2] + 1) <= 120:
            break
    a, b = mosaic(before, z, rng), mosaic(after, z, rng)
    img = Image.new("RGB", (a.width, a.height * 2 + 12), (255, 255, 255))
    img.paste(a, (0, 0)); img.paste(b, (0, a.height + 12))
    if img.width > 2400:
        img = img.resize((2400, int(img.height * 2400 / img.width)))
    img.save(out, quality=85)
    print("preview", out, "zoom", z)


if __name__ == "__main__":
    c, *a = sys.argv[1:]
    {"land": cmd_land, "mask": cmd_mask, "preview": cmd_preview}[c](*a)
