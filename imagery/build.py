"""Fresh satellite base map from free Copernicus Sentinel-2 data (CC BY / Copernicus licence).

Steps:
 1. find clear dry-season scenes (Oct-Mar) over the area
 2. per 2048 px chunk: median of the clearest scenes -> one cloud-free master image (Web Mercator, zoom-14 pixel)
 3. save the master as a GeoTIFF (kept for later re-use: re-tiling, other zooms, other colour)
 4. cut map tiles z8..z14 (WebP, transparent outside the area) into MBTiles -> PMTiles
 5. preview pictures
Usage: python build.py <name> <west> <south> <east> <north>
"""
import io, json, math, os, sqlite3, sys, time
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.transform import from_origin
from rasterio.vrt import WarpedVRT
from rasterio.windows import Window, from_bounds as win_from_bounds
from PIL import Image
from pystac_client import Client

os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
os.environ.setdefault("GDAL_HTTP_MAX_RETRY", "5")
os.environ.setdefault("GDAL_HTTP_RETRY_DELAY", "2")
os.environ.setdefault("VSI_CACHE", "TRUE")

NAME = sys.argv[1]
W, S, E, N = map(float, sys.argv[2:6])
OUT = "out"
os.makedirs(OUT, exist_ok=True)
R = 6378137.0
ORIGIN = math.pi * R
Z = 14
PIX = 2 * ORIGIN / (256 * 2 ** Z)  # metres per pixel at zoom 14
CHUNK = 1024
NEED = 7        # clear views wanted for every pixel
MAX_READS = int(os.environ.get("MAX_READS", "120"))  # most scenes tried per piece
WINDOWS = ["2025-10-01/2026-03-31", "2026-10-01/2026-12-14"]


def merc(lon, lat):
    return lon * ORIGIN / 180, math.log(math.tan((90 + lat) * math.pi / 360)) * R


# snap the master grid to the zoom-14 tile grid so tiles cut cleanly
x0, y1 = merc(W, N)
x1, y0 = merc(E, S)
col0 = math.floor((x0 + ORIGIN) / PIX)
row0 = math.floor((ORIGIN - y1) / PIX)
col1 = math.ceil((x1 + ORIGIN) / PIX)
row1 = math.ceil((ORIGIN - y0) / PIX)
WIDTH, HEIGHT = col1 - col0, row1 - row0
GX0, GY1 = -ORIGIN + col0 * PIX, ORIGIN - row0 * PIX
TRANSFORM = from_origin(GX0, GY1, PIX, PIX)
print(f"master grid {WIDTH} x {HEIGHT} px, {PIX:.3f} m/px", flush=True)

# 1. scenes
cat = Client.open("https://earth-search.aws.element84.com/v1")
items = []
for dt in WINDOWS:
    items += list(cat.search(collections=["sentinel-2-l2a"], bbox=[W, S, E, N], datetime=dt,
                             query={"eo:cloud_cover": {"lt": 10}}, max_items=2000).items())
items.sort(key=lambda i: i.properties.get("eo:cloud_cover", 100))
print("scenes found", len(items), flush=True)


def wgs_of(mx, my):
    return mx / ORIGIN * 180, math.degrees(2 * math.atan(math.exp(my / R)) - math.pi / 2)


def read_scene(item, tr, w, h):
    href = item.assets["visual"].href
    for attempt in range(3):
        try:
            with rasterio.open(href) as src, WarpedVRT(src, crs="EPSG:3857", transform=tr, width=w, height=h,
                                                         resampling=Resampling.bilinear) as vrt:
                return vrt.read([1, 2, 3])
        except Exception as e:
            print("  retry", item.id, e, flush=True)
            time.sleep(5)
    return None


master_path = f"{OUT}/{NAME}-master.tif"
profile = dict(driver="GTiff", width=WIDTH, height=HEIGHT, count=3, dtype="uint8", crs="EPSG:3857",
               transform=TRANSFORM, tiled=True, blockxsize=512, blockysize=512, compress="deflate",
               predictor=2, BIGTIFF="IF_SAFER", photometric="RGB")
used = {}
t0 = time.time()
with rasterio.open(master_path, "w", **profile) as dst:
    for cy in range(0, HEIGHT, CHUNK):
        for cx in range(0, WIDTH, CHUNK):
            w, h = min(CHUNK, WIDTH - cx), min(CHUNK, HEIGHT - cy)
            cx0, cy1 = GX0 + cx * PIX, GY1 - cy * PIX
            tr = from_origin(cx0, cy1, PIX, PIX)
            lw, ls = wgs_of(cx0, cy1 - h * PIX)
            le, ln = wgs_of(cx0 + w * PIX, cy1)
            cand = [i for i in items if not (i.bbox[2] < lw or i.bbox[0] > le or i.bbox[3] < ls or i.bbox[1] > ln)][:MAX_READS]
            if not cand:
                continue
            stack, count, k = [], np.zeros((h, w), np.int16), 0
            with ThreadPoolExecutor(max_workers=6) as ex:
                while k < len(cand):
                    batch = cand[k:k + 6]
                    k += len(batch)
                    for it, arr in zip(batch, ex.map(lambda it: read_scene(it, tr, w, h), batch)):
                        if arr is None:
                            continue
                        ok = arr.sum(0) > 0
                        if ok.mean() < 0.02:
                            continue
                        stack.append(arr)
                        count += ok
                        used[it.id] = it.properties.get("eo:cloud_cover")
                    if stack and (count >= NEED).mean() > 0.995:
                        break
            if not stack:
                continue
            a = np.stack(stack).astype(np.float32)
            a[a == 0] = np.nan
            with np.errstate(all="ignore"):
                med = np.nanmedian(a, axis=0)
            med = np.nan_to_num(med).clip(0, 255).astype(np.uint8)
            print(f"chunk {cx},{cy} scenes={len(stack)} min_views={int(count.min())} t={time.time() - t0:.0f}s", flush=True)
            dst.write(med, window=Window(cx, cy, w, h))
    dst.update_tags(source="Contains modified Copernicus Sentinel data 2025-2026 (Sentinel-2 L2A, median of clear dry-season scenes)",
                    area=f"{W},{S},{E},{N}")

with open(f"{OUT}/{NAME}-scenes.json", "w") as fh:
    json.dump(used, fh, indent=1)

# 2. one colour stretch for the whole area (from a reduced copy)
with rasterio.open(master_path) as src:
    small = src.read(out_shape=(3, max(1, HEIGHT // 8), max(1, WIDTH // 8)), resampling=Resampling.average)
valid = small.sum(0) > 0
vals = small[:, valid].astype(np.float32)
LO, HI = float(np.percentile(vals, 1)), float(np.percentile(vals, 99.5))
print("stretch", LO, HI, flush=True)
json.dump({"lo": LO, "hi": HI}, open(f"{OUT}/{NAME}-stretch.json", "w"))
LUT = np.clip((np.arange(256) - LO) / max(HI - LO, 1) * 255, 0, 255).astype(np.uint8)


def tone(rgb):
    return LUT[rgb]


# 3. tiles z8..z14 into MBTiles
mb = f"{OUT}/{NAME}.mbtiles"
if os.path.exists(mb):
    os.remove(mb)
db = sqlite3.connect(mb)
db.executescript("CREATE TABLE metadata (name text, value text);"
                 "CREATE TABLE tiles (zoom_level integer, tile_column integer, tile_row integer, tile_data blob);"
                 "CREATE UNIQUE INDEX tile_index on tiles (zoom_level, tile_column, tile_row);")
meta = {"name": NAME, "format": "webp", "type": "baselayer", "minzoom": "8", "maxzoom": str(Z),
        "bounds": f"{W},{S},{E},{N}", "center": f"{(W + E) / 2},{(S + N) / 2},11",
        "attribution": "Contains modified Copernicus Sentinel data 2025-2026"}
db.executemany("INSERT INTO metadata VALUES (?, ?)", meta.items())
count = 0
with rasterio.open(master_path) as src:
    for z in range(8, Z + 1):
        n = 2 ** z
        span = 2 * ORIGIN / n
        tx0 = int((W + 180) / 360 * n)
        tx1 = int((E + 180) / 360 * n)
        ty0 = int((1 - math.asinh(math.tan(math.radians(N))) / math.pi) / 2 * n)
        ty1 = int((1 - math.asinh(math.tan(math.radians(S))) / math.pi) / 2 * n)
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                bx0 = -ORIGIN + tx * span
                by1 = ORIGIN - ty * span
                win = win_from_bounds(bx0, by1 - span, bx0 + span, by1, transform=src.transform)
                rgb = src.read(window=win, out_shape=(3, 256, 256), boundless=True, fill_value=0,
                               resampling=Resampling.average if z < Z else Resampling.bilinear)
                filled = rgb.sum(0) > 0
                if not filled.any():
                    continue
                img = np.dstack([tone(rgb[0]), tone(rgb[1]), tone(rgb[2]), np.where(filled, 255, 0).astype(np.uint8)])
                buf = io.BytesIO()
                if filled.all():
                    Image.fromarray(img[:, :, :3]).save(buf, "WEBP", quality=82, method=4)
                else:
                    Image.fromarray(img, "RGBA").save(buf, "WEBP", quality=82, method=4)
                db.execute("INSERT INTO tiles VALUES (?, ?, ?, ?)", (z, tx, n - 1 - ty, buf.getvalue()))
                count += 1
        db.commit()
        print(f"zoom {z} done, tiles so far {count}", flush=True)
db.close()

# 4. previews: whole area + a few close-ups (toned)
with rasterio.open(master_path) as src:
    ov = src.read(out_shape=(3, HEIGHT * 2400 // max(WIDTH, HEIGHT), WIDTH * 2400 // max(WIDTH, HEIGHT)),
                  resampling=Resampling.average)
    Image.fromarray(np.dstack([tone(b) for b in ov])).save(f"{OUT}/{NAME}-overview.jpg", quality=88)
    spots = json.loads(os.environ.get("SPOTS", "[]"))
    for label, lon, lat in spots:
        mx, my = merc(lon, lat)
        half = 1024 * PIX
        win = win_from_bounds(mx - half, my - half, mx + half, my + half, transform=src.transform)
        rgb = src.read(window=win, out_shape=(3, 2048, 2048), boundless=True, fill_value=0)
        Image.fromarray(np.dstack([tone(b) for b in rgb])).save(f"{OUT}/{NAME}-spot-{label}.jpg", quality=90)
print("done", count, "tiles", flush=True)
