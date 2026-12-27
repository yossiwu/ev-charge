"""Builds speeds.json, the speed limits the site looks up in the browser.

Source: OpenStreetMap roads as published monthly by Overture Maps (ODbL).
Run:  pip install pyarrow shapely && python tools/build-speeds.py 2026-12-16.0
"""
import json, os, sys
import numpy as np, pyarrow.compute as pc, pyarrow.dataset as ds, pyarrow.fs as fs, shapely
from shapely.ops import linemerge, substring

release = sys.argv[1]
MIN_LIMIT = 70   # slower roads use Google's expected speed, which includes traffic lights
M = np.array([94500, 111200])  # metres per degree around Israel
# rough outline, a little wider than the country
AREA = shapely.Polygon([(34.90,29.49),(34.98,29.55),(35.18,30.5),(35.40,31.0),(35.48,31.49),(35.56,31.76),(35.55,32.4),(35.57,32.63),(35.72,32.72),(35.9,32.72),(35.9,33.3),(35.62,33.27),(35.5,33.09),(35.1,33.09),(34.95,32.8),(34.75,32.05),(34.5,31.6),(34.57,31.54),(34.36,31.29),(34.27,31.22)]).buffer(0.02)
MAJOR = ['motorway', 'trunk', 'primary', 'secondary', 'tertiary']

s3 = fs.S3FileSystem(anonymous=True, region='us-west-2', proxy_options=os.environ.get('HTTPS_PROXY') or None,
                     tls_ca_file_path=os.environ.get('SSL_CERT_FILE'))
x0, y0, x1, y1 = AREA.bounds
f = pc.field
table = ds.dataset(f'overturemaps-us-west-2/release/{release}/theme=transportation/type=segment/', filesystem=s3).to_table(
    columns=['geometry', 'class', 'speed_limits'],
    filter=(f('bbox', 'xmin') < x1) & (f('bbox', 'xmax') > x0) & (f('bbox', 'ymin') < y1) & (f('bbox', 'ymax') > y0)
           & (f('subtype') == 'road') & f('class').isin(MAJOR + ['unclassified', 'residential', 'service']))
geo = shapely.from_wkb(table['geometry'].to_numpy(zero_copy_only=False))
inside = shapely.intersects(AREA, geo)
geo = shapely.transform(geo, lambda a: a * M)

fast, other = {}, []
for g, limits, ok in zip(geo, table['speed_limits'].to_pylist(), inside):
    if not ok: continue
    at = 0.0
    rules = sorted((x for x in limits or [] if x['max_speed'] and x['max_speed']['unit'] == 'km/h'
                    and not (x['when'] and any(x['when'].values()))), key=lambda x: (x['between'] or [0, 1])[0])
    for x in rules:
        a, b = x['between'] or [0, 1]
        if x['max_speed']['value'] < MIN_LIMIT or b <= a: continue
        if a > at: other.append(substring(g, at, a, normalized=True))
        fast.setdefault(x['max_speed']['value'], []).append(substring(g, a, b, normalized=True) if (a, b) != (0, 1) else g)
        at = b
    if at < 1: other.append(substring(g, at, 1, normalized=True) if at else g)

# Roads without a usable limit matter only beside a fast road, so a route on them isn't given its limit.
near = shapely.STRtree([g for v in fast.values() for g in v])
other = np.array(other, dtype=object)
hit = np.unique(near.query(other, predicate='dwithin', distance=30)[0])
zone = lambda g: g.intersection(shapely.union_all(near.geometries[near.query(g, predicate='dwithin', distance=30)]).buffer(60, quad_segs=2))
fast[0] = [zone(g) for g in other[hit]]

def encode(line):
    """Google's polyline encoding, 5 decimals, lat then lng."""
    out, last = [], (0, 0)
    for lng, lat in np.round(np.asarray(line.coords) / M * 1e5).astype(int).tolist():
        for v, w in ((lat, last[0]), (lng, last[1])):
            d = (v - w) << 1 if v >= w else ~((v - w) << 1)
            while d >= 32: out.append(chr((32 | d & 31) + 63)); d >>= 5
            out.append(chr(d + 63))
        last = (lat, lng)
    return ''.join(out)

roads = {}
for limit, lines in sorted(fast.items()):
    parts = [p for g in lines for p in shapely.get_parts(g) if p.geom_type == 'LineString' and p.length > 1]
    merged = shapely.get_parts(linemerge(parts))
    roads[limit] = [encode(p.simplify(4)) for p in merged]
    print(limit, len(merged), 'lines', round(sum(p.length for p in merged) / 1000), 'km')
with open(os.path.join(os.path.dirname(__file__), '..', 'speeds.json'), 'w') as out:
    json.dump({'source': '© OpenStreetMap contributors, ODbL 1.0, via Overture Maps', 'date': release[:10], 'roads': roads}, out, ensure_ascii=False, separators=(',', ':'))
