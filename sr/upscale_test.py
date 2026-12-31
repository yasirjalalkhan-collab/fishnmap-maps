"""AI sharpening test (x4) on a small Karachi crop.

Model: Real-ESRGAN x4plus (BSD-3-Clause, Xintao Wang et al.), official weights from
https://github.com/xinntao/Real-ESRGAN/releases/tag/v0.1.0, checked by SHA-256 below and
loaded with weights_only=True so the file cannot run code. The network is written out here
(same layer names as the original RRDBNet) so no extra packages are needed.
The added detail is the model's guess, not observed: not for navigation.
"""
import hashlib, json, math, sys, time

import numpy as np
import rasterio
import torch
import torch.nn as nn
import torch.nn.functional as F
from PIL import Image, ImageDraw
from rasterio.windows import Window

WEIGHTS = "sr/RealESRGAN_x4plus.pth"
WEIGHTS_SHA256 = "4fa0d38905f75ac06eb49a7951b426670021be3018265fd191d2125df9d682f1"
MASTER, STRETCH = sys.argv[1], sys.argv[2]
LON, LAT, SIZE = 66.985, 24.835, 512   # Kemari port and Manora, about 5 km across
OUT = "sr/out"


class RDB(nn.Module):
    def __init__(self, nf=64, gc=32):
        super().__init__()
        self.conv1 = nn.Conv2d(nf, gc, 3, 1, 1)
        self.conv2 = nn.Conv2d(nf + gc, gc, 3, 1, 1)
        self.conv3 = nn.Conv2d(nf + 2 * gc, gc, 3, 1, 1)
        self.conv4 = nn.Conv2d(nf + 3 * gc, gc, 3, 1, 1)
        self.conv5 = nn.Conv2d(nf + 4 * gc, nf, 3, 1, 1)
        self.lrelu = nn.LeakyReLU(0.2, inplace=True)

    def forward(self, x):
        x1 = self.lrelu(self.conv1(x))
        x2 = self.lrelu(self.conv2(torch.cat((x, x1), 1)))
        x3 = self.lrelu(self.conv3(torch.cat((x, x1, x2), 1)))
        x4 = self.lrelu(self.conv4(torch.cat((x, x1, x2, x3), 1)))
        x5 = self.conv5(torch.cat((x, x1, x2, x3, x4), 1))
        return x5 * 0.2 + x


class RRDB(nn.Module):
    def __init__(self, nf=64, gc=32):
        super().__init__()
        self.rdb1, self.rdb2, self.rdb3 = RDB(nf, gc), RDB(nf, gc), RDB(nf, gc)

    def forward(self, x):
        return self.rdb3(self.rdb2(self.rdb1(x))) * 0.2 + x


class RRDBNet(nn.Module):
    def __init__(self, nf=64, nb=23, gc=32):
        super().__init__()
        self.conv_first = nn.Conv2d(3, nf, 3, 1, 1)
        self.body = nn.Sequential(*[RRDB(nf, gc) for _ in range(nb)])
        self.conv_body = nn.Conv2d(nf, nf, 3, 1, 1)
        self.conv_up1 = nn.Conv2d(nf, nf, 3, 1, 1)
        self.conv_up2 = nn.Conv2d(nf, nf, 3, 1, 1)
        self.conv_hr = nn.Conv2d(nf, nf, 3, 1, 1)
        self.conv_last = nn.Conv2d(nf, 3, 3, 1, 1)
        self.lrelu = nn.LeakyReLU(0.2, inplace=True)

    def forward(self, x):
        feat = self.conv_first(x)
        feat = feat + self.conv_body(self.body(feat))
        feat = self.lrelu(self.conv_up1(F.interpolate(feat, scale_factor=2, mode="nearest")))
        feat = self.lrelu(self.conv_up2(F.interpolate(feat, scale_factor=2, mode="nearest")))
        return self.conv_last(self.lrelu(self.conv_hr(feat)))


def merc(lon, lat):
    r = 6378137.0
    return r * math.radians(lon), r * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def main():
    digest = hashlib.sha256(open(WEIGHTS, "rb").read()).hexdigest()
    assert digest == WEIGHTS_SHA256, f"weights hash mismatch: {digest}"
    net = RRDBNet()
    net.load_state_dict(torch.load(WEIGHTS, map_location="cpu", weights_only=True)["params_ema"], strict=True)
    net.eval()
    torch.set_num_threads(4)

    st = json.load(open(STRETCH))
    lut = np.clip((np.arange(256) - st["lo"]) / max(st["hi"] - st["lo"], 1) * 255, 0, 255).astype(np.uint8)
    with rasterio.open(MASTER) as src:
        x, y = merc(LON, LAT)
        col, row = ~src.transform * (x, y)
        win = Window(int(col) - SIZE // 2, int(row) - SIZE // 2, SIZE, SIZE)
        rgb = lut[src.read(window=win)]            # 3 x H x W, toned like the map tiles
    src_img = Image.fromarray(np.transpose(rgb, (1, 2, 0)))

    # x4 in tiles with overlap so the edges match
    t, pad, s = 128, 12, 4
    a = torch.from_numpy(rgb.astype(np.float32) / 255.0)[None]
    out = torch.zeros(1, 3, SIZE * s, SIZE * s)
    t0 = time.time()
    with torch.inference_mode():
        for y0 in range(0, SIZE, t):
            for x0 in range(0, SIZE, t):
                ya, xa = max(0, y0 - pad), max(0, x0 - pad)
                yb, xb = min(SIZE, y0 + t + pad), min(SIZE, x0 + t + pad)
                o = net(a[:, :, ya:yb, xa:xb]).clamp(0, 1)
                oy, ox = (y0 - ya) * s, (x0 - xa) * s
                out[:, :, y0 * s:(y0 + t) * s, x0 * s:(x0 + t) * s] = o[:, :, oy:oy + t * s, ox:ox + t * s]
        print(f"done in {time.time() - t0:.0f}s", flush=True)
    ai = Image.fromarray((out[0].permute(1, 2, 0).numpy() * 255 + 0.5).astype(np.uint8))

    import os
    os.makedirs(OUT, exist_ok=True)
    now = src_img.resize(ai.size, Image.NEAREST)    # what zooming in shows today
    now.save(f"{OUT}/karachi-now-x4.jpg", quality=90)
    ai.save(f"{OUT}/karachi-ai-x4.jpg", quality=90)
    # side by side of a 640 px piece (port area), now on the right, AI on the left (Urdu reading order)
    box = (ai.width // 2 - 320, ai.height // 2 - 320, ai.width // 2 + 320, ai.height // 2 + 320)
    pair = Image.new("RGB", (1300, 690), (10, 37, 64))
    pair.paste(ai.crop(box), (10, 40))
    pair.paste(now.crop(box), (650, 40))
    d = ImageDraw.Draw(pair)
    d.text((20, 12), "AI x4 (Real-ESRGAN) - guessed detail, not for navigation", fill=(255, 255, 255))
    d.text((660, 12), "Now (Sentinel-2, 10 m)", fill=(255, 255, 255))
    pair.save(f"{OUT}/karachi-compare.jpg", quality=92)


if __name__ == "__main__":
    main()
