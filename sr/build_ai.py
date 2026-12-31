"""AI x4 sharpening for a whole area, as extra map zooms 15-16.

  python sr/build_ai.py tiles NAME MASTER STRETCH SHARD NSHARDS   -> sr/out/NAME-part-SHARD.mbtiles (zoom 16)
  python sr/build_ai.py merge NAME PARTS_DIR                      -> sr/out/NAME-ai.mbtiles (zoom 15 + 16)

The master image is on the zoom-14 pixel grid, so x4 gives zoom 16 directly. Work is cut into
512 x 512 px pieces on the global grid (= 8 x 8 tiles at zoom 16). Open sea with nothing on it
is skipped: there the map keeps showing the normal zoom-14 picture.
Model and checks: see sr/NOTICE.md. The added detail is a guess, not observed: not for navigation.
"""
import io, json, math, os, sqlite3, sys, time

import numpy as np

R = 6378137.0
ORIGIN = math.pi * R
PIX = 2 * ORIGIN / (256 * 2 ** 14)
PIECE = 512          # zoom-14 px per piece
PAD = 12             # context around each model tile
T = 128              # model tile (zoom-14 px)
OUTDIR = "sr/out"


def new_db(path, name, minz):
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE metadata (name text, value text);"
                     "CREATE TABLE tiles (zoom_level integer, tile_column integer, tile_row integer, tile_data blob);"
                     "CREATE UNIQUE INDEX tile_index on tiles (zoom_level, tile_column, tile_row);")
    return db


def webp(arr):
    from PIL import Image
    buf = io.BytesIO()
    if arr.shape[2] == 4 and arr[:, :, 3].min() == 255:
        arr = arr[:, :, :3]
    Image.fromarray(arr, "RGBA" if arr.shape[2] == 4 else "RGB").save(buf, "WEBP", quality=80, method=4)
    return buf.getvalue()


def tiles(name, master, stretch, shard, nshards):
    import rasterio
    import torch
    from rasterio.windows import Window
    sys.path.insert(0, os.path.dirname(__file__))
    from upscale_test import RRDBNet, WEIGHTS, WEIGHTS_SHA256
    import hashlib
    assert hashlib.sha256(open(WEIGHTS, "rb").read()).hexdigest() == WEIGHTS_SHA256
    net = RRDBNet()
    net.load_state_dict(torch.load(WEIGHTS, map_location="cpu", weights_only=True)["params_ema"], strict=True)
    net.eval()
    torch.set_num_threads(os.cpu_count() or 4)

    st = json.load(open(stretch))
    lut = np.clip((np.arange(256) - st["lo"]) / max(st["hi"] - st["lo"], 1) * 255, 0, 255).astype(np.uint8)
    os.makedirs(OUTDIR, exist_ok=True)
    db = new_db(f"{OUTDIR}/{name}-part-{shard}.mbtiles", name, 16)
    n16 = 2 ** 16
    with rasterio.open(master) as src:
        col0 = round((src.transform.c + ORIGIN) / PIX)
        row0 = round((ORIGIN - src.transform.f) / PIX)
        W, H = src.width, src.height
        gx0, gy0 = (col0 // PIECE) * PIECE, (row0 // PIECE) * PIECE
        pieces = [(gx, gy) for gy in range(gy0, row0 + H, PIECE) for gx in range(gx0, col0 + W, PIECE)]
        mine = pieces[shard::nshards]
        print(f"{name}: {len(pieces)} pieces, shard {shard}/{nshards} has {len(mine)}", flush=True)
        t0, done, skipped, ntiles = time.time(), 0, 0, 0
        for gx, gy in mine:
            c, r = gx - col0 - PAD, gy - row0 - PAD
            raw = src.read(window=Window(c, r, PIECE + 2 * PAD, PIECE + 2 * PAD), boundless=True, fill_value=0)
            filled = raw.sum(0) > 0
            core = filled[PAD:-PAD, PAD:-PAD]
            if not core.any():
                skipped += 1
                continue
            rgb = lut[raw]
            lum = rgb[:, PAD:-PAD, PAD:-PAD].mean(0)[core]
            if lum.mean() < 70 and lum.std() < 6:          # plain open sea
                skipped += 1
                continue
            a = torch.from_numpy(rgb.astype(np.float32) / 255.0)[None]
            out = np.zeros((PIECE * 4, PIECE * 4, 3), np.uint8)
            with torch.inference_mode():
                for y in range(0, PIECE, T):
                    for x in range(0, PIECE, T):
                        o = net(a[:, :, y:y + T + 2 * PAD, x:x + T + 2 * PAD]).clamp(0, 1)
                        o = o[0, :, PAD * 4:(PAD + T) * 4, PAD * 4:(PAD + T) * 4]
                        out[y * 4:(y + T) * 4, x * 4:(x + T) * 4] = (o.permute(1, 2, 0).numpy() * 255 + 0.5).astype(np.uint8)
            alpha = np.repeat(np.repeat(core, 4, 0), 4, 1).astype(np.uint8) * 255
            img = np.dstack([out, alpha])
            tx0, ty0 = gx // 64, gy // 64
            for j in range(8):
                for i in range(8):
                    t = img[j * 256:(j + 1) * 256, i * 256:(i + 1) * 256]
                    if t[:, :, 3].max() == 0:
                        continue
                    db.execute("INSERT OR REPLACE INTO tiles VALUES (16, ?, ?, ?)", (tx0 + i, n16 - 1 - (ty0 + j), webp(t)))
                    ntiles += 1
            done += 1
            if done % 10 == 0:
                db.commit()
                print(f"  {done} sharpened, {skipped} skipped, {ntiles} tiles, {time.time() - t0:.0f}s", flush=True)
    db.commit()
    db.close()
    print(f"shard done: {done} sharpened, {skipped} skipped, {ntiles} tiles, {time.time() - t0:.0f}s", flush=True)


def merge(name, parts_dir):
    from PIL import Image
    os.makedirs(OUTDIR, exist_ok=True)
    path = f"{OUTDIR}/{name}-ai.mbtiles"
    db = new_db(path, name, 15)
    for f in sorted(os.listdir(parts_dir)):
        if f.endswith(".mbtiles"):
            db.execute("ATTACH DATABASE ? AS p", (os.path.join(parts_dir, f),))
            db.execute("INSERT OR REPLACE INTO tiles SELECT * FROM p.tiles")
            db.commit()
            db.execute("DETACH DATABASE p")
    # zoom 15 from the zoom-16 tiles (missing quarters stay see-through)
    rows = db.execute("SELECT tile_column, tile_row FROM tiles WHERE zoom_level = 16").fetchall()
    parents = {(x // 2, y // 2) for x, y in rows}
    for px, py in parents:
        canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        for dx in (0, 1):
            for dy in (0, 1):
                row = db.execute("SELECT tile_data FROM tiles WHERE zoom_level=16 AND tile_column=? AND tile_row=?",
                                 (px * 2 + dx, py * 2 + dy)).fetchone()
                if row:
                    # tile_row is flipped (TMS): the higher row is the upper child
                    canvas.paste(Image.open(io.BytesIO(row[0])).convert("RGBA"), (dx * 256, (1 - dy) * 256))
        small = np.array(canvas.resize((256, 256), Image.LANCZOS))
        db.execute("INSERT OR REPLACE INTO tiles VALUES (15, ?, ?, ?)", (px, py, webp(small)))
    db.commit()
    xs = [x for x, _ in rows]
    ys = [(2 ** 16 - 1 - y) for _, y in rows]
    def lon(x): return x / 2 ** 16 * 360 - 180
    def lat(y): return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / 2 ** 16))))
    W_, E_, N_, S_ = lon(min(xs)), lon(max(xs) + 1), lat(min(ys)), lat(max(ys) + 1)
    meta = {"name": f"{name}-ai", "format": "webp", "type": "overlay", "minzoom": "15", "maxzoom": "16",
            "bounds": f"{W_},{S_},{E_},{N_}", "center": f"{(W_ + E_) / 2},{(S_ + N_) / 2},15",
            "attribution": "Contains modified Copernicus Sentinel data 2025-2026; AI-sharpened (Real-ESRGAN), not for navigation",
            "description": "AI x4 sharpening of the Sentinel-2 base map. Added detail is generated, not observed."}
    db.executemany("INSERT INTO metadata VALUES (?, ?)", meta.items())
    db.commit()
    n15 = db.execute("SELECT count(*) FROM tiles WHERE zoom_level=15").fetchone()[0]
    print(f"merged {name}: {len(rows)} tiles at 16, {n15} at 15", flush=True)
    db.close()


if __name__ == "__main__":
    if sys.argv[1] == "tiles":
        tiles(sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]), int(sys.argv[6]))
    else:
        merge(sys.argv[2], sys.argv[3])
