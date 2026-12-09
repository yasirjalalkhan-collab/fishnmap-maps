#!/usr/bin/env bash
# چار علاقائی نقشے: Protomaps بیس میپ + GEBCO گہرائی کی لکیریں (اگر قابلِ اعتماد ذریعہ ملے)
set -euo pipefail
cd "$(dirname "$0")/.."
WORK=work; DIST=dist
rm -rf "$WORK" "$DIST"; mkdir -p "$WORK" "$DIST"
MAXZOOM=$(jq -r .maxzoom packs.json)

# بیس میپ کا تازہ ترین روزانہ بلڈ
SRC=""
for i in $(seq 1 40); do
  d=$(date -u -d "$i days ago" +%Y%m%d)
  if curl -sfI "https://build.protomaps.com/$d.pmtiles" > /dev/null; then
    SRC="https://build.protomaps.com/$d.pmtiles"; break
  fi
done
test -n "$SRC"
echo "Basemap: $SRC"

DEPTH=0
if python3 scripts/fetch_bathy.py "$WORK/bathy.tif" "$WORK/bathy.json"; then
  LEVELS=$(jq -r '.depths | map(-.) | sort | map(tostring) | join(" ")' packs.json)
  gdal_contour -q -a elev -fl $LEVELS "$WORK/bathy.tif" "$WORK/contours.gpkg"
  ogr2ogr -f GeoJSONSeq "$WORK/contours.geojsons" "$WORK/contours.gpkg" -dialect sqlite \
    -sql "SELECT geom, CAST(ROUND(-elev) AS INTEGER) AS depth FROM contour"
  echo "Contours: $(wc -l < "$WORK/contours.geojsons") lines"
  test "$(wc -l < "$WORK/contours.geojsons")" -gt 10
  # رنگین گہرائی (منظور شدہ ڈیزائن): پٹے بطور خانے (dmin تا dmax میٹر)، خشکی کا پٹا بھی (ساحل کیلئے)
  FILL_LEVELS=$(jq -r '.fill_depths | map(-.) | sort | map(tostring) | join(" ")' packs.json)
  gdal_contour -q -p -amin emin -amax emax -fl -10000 $FILL_LEVELS 0 10000 "$WORK/bathy.tif" "$WORK/fill.gpkg"
  ogr2ogr -f GeoJSONSeq "$WORK/bands.geojsons" "$WORK/fill.gpkg" -dialect sqlite \
    -sql "SELECT geom, CAST(ROUND(-emax) AS INTEGER) AS dmin, CAST(ROUND(-emin) AS INTEGER) AS dmax FROM contour"
  # صرف ساحل سے سو کلومیٹر تک، ایک صاف حد کے ساتھ؛ سارا ساحل ہر پیک میں (پیکوں کی حدوں پر ٹکڑے نہیں)
  python3 scripts/coast_zone.py "$WORK/bands.geojsons" "$WORK/contours.geojsons" "$WORK/fill.geojsons" "$WORK/lines.geojsons"
  tippecanoe -q -o "$WORK/depth.pmtiles" -l depth -Z6 -z"$MAXZOOM" -y depth \
    --no-feature-limit --no-tile-size-limit --simplification=4 --force "$WORK/lines.geojsons"
  tippecanoe -q -o "$WORK/fill.pmtiles" -l depthfill -Z6 -z"$MAXZOOM" -y dmin -y dmax \
    --no-feature-limit --no-tile-size-limit --simplification=6 --detect-shared-borders --force "$WORK/fill.geojsons"
  DEPTH=1
fi

while IFS= read -r row; do
  id=$(jq -r .id <<< "$row")
  bbox=$(jq -r '.bbox | map(tostring) | join(",")' <<< "$row")
  read -r W S E N <<< "$(jq -r '.bbox | map(tostring) | join(" ")' <<< "$row")"
  echo "== $id ($bbox)"
  pmtiles extract "$SRC" "$WORK/base-$id.pmtiles" --bbox="$bbox" --maxzoom="$MAXZOOM"
  if [ "$DEPTH" = 1 ]; then
    tile-join -q -f --no-tile-size-limit -o "$DIST/$id.pmtiles" "$WORK/base-$id.pmtiles" "$WORK/depth.pmtiles" "$WORK/fill.pmtiles"
  else
    cp "$WORK/base-$id.pmtiles" "$DIST/$id.pmtiles"
  fi
  pmtiles show "$DIST/$id.pmtiles" > "$WORK/show-$id.txt"; head -20 "$WORK/show-$id.txt"
  # گہرائی کی تہہ واقعی موجود ہو
  if [ "$DEPTH" = 1 ]; then pmtiles show "$DIST/$id.pmtiles" --metadata | jq -e '.vector_layers | map(.id) | index("depth") != null'; fi
  ls -la "$DIST/$id.pmtiles"
done < <(jq -c '.packs[]' packs.json)
