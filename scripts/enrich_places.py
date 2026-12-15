#!/usr/bin/env python3
"""Fill in place details from open datasets, in one pass per source (no Google, no rate-limited APIs).

Sources, in order (a later source only fills what is still missing):
  1. Overture Maps Places (CDLA-Permissive-2.0) on public S3, no account needed; read with filter
     pushdown, so only the row groups near the cities are fetched (a few minutes).
  2. Foursquare Open Source Places (Apache 2.0) on Hugging Face, downloaded whole (~15 GB, ~1 min)
     and scanned one row group at a time, so memory stays small. Official release with HF_TOKEN,
     else a community mirror.

For each source, a streaming pass reads only records inside each city's ~25 km area, then places
are matched by exact name, then close name. Adds, only where missing: "ad" address, "ph" phone,
"w" website, "cu" cuisine (Food/Nightlife), "ll" [lat, lon]. Marks "x": 1 only when both sources
flag the place closed; places flagged by one source are listed in the report for a manual check.

Usage: python3 scripts/enrich_places.py <data file> [--max-minutes 25] [--report report.md]
"""
import argparse, json, math, os, re, struct, subprocess, sys, time, urllib.request
import numpy as np
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.fs as pafs
import pyarrow.parquet as pq

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fetch_place_images import load_places, save_places, load_coords, name_matches, norm, tokens

FSQ_OFFICIAL, FSQ_MIRROR = 'foursquare/fsq-os-places', 'do-me/foursquare_places_100M'
OVERTURE = 's3://overturemaps-us-west-2/release'
BOX_KM = 25


def km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def join_addr(street, postcode, locality):
    street = (street or '').strip()
    if not street:
        return None
    place = ' '.join(x for x in (postcode, locality) if x)
    return f'{street}, {place}' if place else street


def fsq_cuisine(labels):
    for lab in labels or []:
        last = lab.split('>')[-1].strip()
        if lab.startswith('Dining and Drinking') and last not in ('Restaurant', 'Bar', 'Café', 'Cafe'):
            return re.sub(r'\s+(Restaurant|Place|Joint|Shop|Bar)$', '', last) or None
    return None


def ov_cuisine(cat):
    if not cat or not cat.endswith('_restaurant') or cat == 'restaurant':
        return None
    return cat[:-len('_restaurant')].replace('_', ' ').capitalize()


class Areas:
    """City areas on a 0.5-degree grid, plus the words used in each city's place names."""
    def __init__(self, boxes, places):
        self.cells = {}
        for c, s_, n_, w_, e_ in boxes:
            for gi in range(math.floor(s_ * 2), math.floor(n_ * 2) + 1):
                for gj in range(math.floor(w_ * 2), math.floor(e_ * 2) + 1):
                    self.cells.setdefault((gi, gj), []).append((c, s_, n_, w_, e_))
        self.keys = np.array(sorted(gi * 10000 + gj for gi, gj in self.cells), dtype=np.int64)
        self.words = {}
        for c, ps in places.items():
            for p in ps:
                for t in tokens(p['n']) or {norm(p['n'])}:
                    self.words.setdefault(c, {}).setdefault(t, []).append(p['n'])
        self.boxes = boxes

    def mask(self, lat, lon):
        ok = np.isfinite(lat) & np.isfinite(lon)
        key = np.where(ok, np.floor(np.nan_to_num(lat) * 2).astype(np.int64) * 10000 + np.floor(np.nan_to_num(lon) * 2).astype(np.int64), -1)
        return ok & np.isin(key, self.keys)

    def city(self, lat, lon, name):
        """The city whose area holds the point and which has a place whose name matches name."""
        toks = None
        for c, s_, n_, w_, e_ in self.cells.get((math.floor(lat * 2), math.floor(lon * 2)), ()):
            if s_ <= lat <= n_ and w_ <= lon <= e_:
                toks = toks or (tokens(name) or {norm(name)})
                words = self.words.get(c, {})
                if any(name_matches(n, name) for t in toks for n in words.get(t, ())):
                    return c
        return None


def wkb_points(col):
    """Latitudes and longitudes from a column of WKB points (NaN where a value is not a 2D point)."""
    lat, lon = np.full(len(col), np.nan), np.full(len(col), np.nan)
    for i, b in enumerate(col.to_pylist()):
        if b and len(b) >= 21:
            bo = '<' if b[0] == 1 else '>'
            if struct.unpack(bo + 'I', b[1:5])[0] % 1000 == 1:
                lon[i], lat[i] = struct.unpack(bo + 'dd', b[5:21])
    return lat, lon


def scan_fsq(path, areas):
    """Read one Foursquare file a row group at a time, keeping rows inside the city areas."""
    cols = ['name', 'latitude', 'longitude', 'address', 'postcode', 'locality', 'tel', 'website', 'date_closed', 'fsq_category_labels']
    pf = pq.ParquetFile(path)
    names = pf.schema_arrow.names
    lower = {n.lower(): n for n in names}
    lat_c = next((lower[k] for k in ('latitude', 'lat') if k in lower), None)
    lon_c = next((lower[k] for k in ('longitude', 'lon', 'lng') if k in lower), None)
    geom = lower.get('geometry') or lower.get('geom')
    if not (lat_c and lon_c) and not geom:
        raise RuntimeError(f'no coordinates in Foursquare file; columns: {names}')
    have = [lower[c] for c in cols if c in lower and c not in ('latitude', 'longitude')]
    print(f'{os.path.basename(path)}: {pf.metadata.num_rows} rows, {pf.num_row_groups} row groups, '
          f'coordinates from {(lat_c, lon_c) if lat_c and lon_c else geom}', flush=True)
    recs = []
    for rg in range(pf.num_row_groups):
        if lat_c and lon_c:
            t = pf.read_row_group(rg, columns=[lat_c, lon_c])
            lat = t[lat_c].to_numpy(zero_copy_only=False).astype(float)
            lon = t[lon_c].to_numpy(zero_copy_only=False).astype(float)
        else:
            lat, lon = wkb_points(pf.read_row_group(rg, columns=[geom])[geom])
        idx = np.nonzero(areas.mask(lat, lon))[0]
        if not idx.size:
            continue
        rows = pf.read_row_group(rg, columns=have).take(pa.array(idx)).to_pylist()
        for i, r in zip(idx, rows):
            r = {k.lower(): v for k, v in r.items()}
            la, lo = float(lat[i]), float(lon[i])
            c = r.get('name') and areas.city(la, lo, r['name'])
            if c:
                recs.append({'city': c, 'name': r['name'], 'll': (la, lo),
                             'ad': join_addr(r.get('address'), r.get('postcode'), r.get('locality')),
                             'ph': r.get('tel'), 'w': r.get('website'), 'closed': r.get('date_closed') is not None,
                             'cu': fsq_cuisine(r.get('fsq_category_labels'))})
    return recs


def foursquare(areas):
    token = os.environ.get('HF_TOKEN')
    repo = FSQ_OFFICIAL if token else FSQ_MIRROR
    req = urllib.request.Request(f'https://huggingface.co/api/datasets/{repo}/tree/main?recursive=1',
                                 headers={'Authorization': f'Bearer {token}'} if token else {})
    with urllib.request.urlopen(req, timeout=60) as r:
        files = [i['path'] for i in json.load(r) if i.get('type') == 'file' and i['path'].endswith('.parquet')
                 and 'categor' not in i['path'].lower()]
    dated = sorted({m.group(1) for f in files for m in [re.search(r'dt=([\d-]+)', f)] if m})
    if dated:
        files = [f for f in files if f'dt={dated[-1]}' in f]
    # Download whole files first: many small range requests to Hugging Face are far slower.
    os.makedirs('/tmp/fsq', exist_ok=True)
    paths, procs, t = [], [], time.time()
    for f in files:
        dest = '/tmp/fsq/' + f.replace('/', '_')
        cmd = ['curl', '-sSfL', '--retry', '3', '-o', dest, f'https://huggingface.co/datasets/{repo}/resolve/main/{f}']
        if token:
            cmd[1:1] = ['-H', f'Authorization: Bearer {token}']
        procs.append(subprocess.Popen(cmd))
        paths.append(dest)
    for pr in procs:
        if pr.wait() != 0:
            raise RuntimeError('Foursquare download failed')
    print(f'Downloaded {len(paths)} Foursquare files ({sum(map(os.path.getsize, paths)) / 1e9:.1f} GB) in {round(time.time() - t)} s', flush=True)
    recs = []
    for path in paths:
        recs += scan_fsq(path, areas)
        os.remove(path)
    return f'Foursquare OS Places ({repo}{", release " + dated[-1] if dated else ""})', recs


def overture(areas):
    with urllib.request.urlopen('https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/?list-type=2&prefix=release/&delimiter=/', timeout=60) as r:
        rel = sorted(re.findall(r'<Prefix>release/(\d[^<]*)/</Prefix>', r.read().decode()))[-1]
    fs = pafs.S3FileSystem(anonymous=True, region='us-west-2')
    dset = ds.dataset(f'overturemaps-us-west-2/release/{rel}/theme=places/type=place/', filesystem=fs, format='parquet')
    xmin, xmax, ymin, ymax = (ds.field('bbox', k) for k in ('xmin', 'xmax', 'ymin', 'ymax'))
    flt = None
    for _, s_, n_, w_, e_ in areas.boxes:
        f = (xmin >= w_) & (xmax <= e_) & (ymin >= s_) & (ymax <= n_)
        flt = f if flt is None else flt | f
    flt = flt & (ds.field('confidence') >= 0.4)
    cols = ['names', 'bbox', 'addresses', 'phones', 'websites', 'operating_status', 'basic_category']
    recs = []
    for batch in dset.to_batches(columns=cols, filter=flt, batch_size=50_000):
        for r in batch.to_pylist():
            name = (r.get('names') or {}).get('primary')
            b = r['bbox']
            lat, lon = (b['ymin'] + b['ymax']) / 2, (b['xmin'] + b['xmax']) / 2
            c = name and areas.city(lat, lon, name)
            if not c:
                continue
            a = (r.get('addresses') or [{}])[0] or {}
            recs.append({'city': c, 'name': name, 'll': (lat, lon),
                         'ad': join_addr(a.get('freeform'), a.get('postcode'), a.get('locality')),
                         'ph': (r.get('phones') or [None])[0], 'w': (r.get('websites') or [None])[0],
                         'closed': (r.get('operating_status') or '') == 'permanently_closed',
                         'cu': ov_cuisine(r.get('basic_category'))})
    return f'Overture Maps Places (release {rel})', recs


def apply(places, coords, recs):
    by_city = {}
    for r in recs:
        by_city.setdefault(r['city'], []).append(r)
    added, closed, matched = {'ad': 0, 'ph': 0, 'w': 0, 'cu': 0, 'll': 0}, [], 0
    for city, rs in by_city.items():
        idx = {}
        for r in rs:
            for t in tokens(r['name']) or {norm(r['name'])}:
                idx.setdefault(t, []).append(r)
        for p in places[city]:
            cands = {id(r): r for t in (tokens(p['n']) or {norm(p['n'])}) for r in idx.get(t, [])}.values()
            exact = [r for r in cands if norm(r['name']) == norm(p['n'])]
            pool = exact or [r for r in cands if name_matches(p['n'], r['name'])]
            if not pool:
                continue
            # closed only when every exact-name record is closed, the name is not a chain, and no open
            # record with a similar name sits within 300 m (a venue that moved or was renamed in place)
            if (exact and len(exact) <= 2 and all(r['closed'] for r in exact) and not p.get('x')
                    and not any(not r['closed'] and km(r['ll'], e['ll']) < 0.3 for r in pool for e in exact)):
                closed.append((city, p['n']))
            use = [r for r in pool if not r['closed']] or pool
            ref = p.get('ll') or coords[city]
            use.sort(key=lambda r: km(ref, r['ll']))
            # a name shared by far-apart records (a chain) is only trusted when the place already has a pin
            if 'll' not in p and len(use) > 1 and km(use[0]['ll'], use[-1]['ll']) > 1:
                continue
            best, matched = use[0], matched + 1
            fields = {'ad': best['ad'], 'ph': best['ph'], 'w': best['w'],
                      'cu': best['cu'] if p.get('c') in ('Food', 'Nightlife') else None,
                      'll': [round(best['ll'][0], 6), round(best['ll'][1], 6)]}
            for k, v in fields.items():
                if v and k not in p:
                    p[k] = v
                    added[k] += 1
    return matched, added, closed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('data_file')
    ap.add_argument('--max-minutes', type=float, default=25)
    ap.add_argument('--report', default='')
    args = ap.parse_args()
    t0 = time.time()
    s, start, end, places = load_places(args.data_file)
    coords = load_coords(s)
    boxes = []
    for c in places:
        if c in coords:
            la, lo = coords[c]
            dla, dlo = BOX_KM / 111, BOX_KM / (111 * max(0.2, math.cos(math.radians(la))))
            boxes.append((c, la - dla, la + dla, lo - dlo, lo + dlo))
    areas = Areas(boxes, places)
    lines = ['## Place enrichment', '']
    flagged = []
    for fetch in (overture, foursquare):
        if time.time() - t0 > args.max_minutes * 60:
            lines.append(f'- Skipped {fetch.__name__}: time budget reached.')
            continue
        try:
            label, recs = fetch(areas)
        except Exception as e:
            print(f'{fetch.__name__} failed: {e}', flush=True)
            lines.append(f'- {fetch.__name__} failed: {str(e)[:200]}')
            continue
        matched, added, closed = apply(places, coords, recs)
        save_places(args.data_file, s, start, end, places)
        s, start, end, places = load_places(args.data_file)
        msg = (f'{label}: {len(recs)} records in city areas, matched {matched} places. Added addresses '
               f'{added["ad"]}, phones {added["ph"]}, websites {added["w"]}, cuisines {added["cu"]}, '
               f'pins {added["ll"]}; {len(closed)} flagged closed ({round((time.time() - t0) / 60, 1)} min).')
        print(msg, flush=True)
        lines.append('- ' + msg)
        flagged.append(set(closed))
    # One source alone is too noisy (renamed venues, other branches), so only mark a place closed
    # when both sources flag it; the rest are listed for a manual check.
    both = set.intersection(*flagged) if len(flagged) == 2 else set()
    for c, n in both:
        for p in places[c]:
            if p['n'] == n:
                p['x'] = 1
    if both:
        save_places(args.data_file, s, start, end, places)
    review = sorted(set().union(*flagged) - both) if flagged else []
    total = sum(len(v) for v in places.values())
    have = {k: sum(1 for v in places.values() for p in v if p.get(k)) for k in ('ad', 'ph', 'w', 'll')}
    summary = (f'Coverage now: address {have["ad"]}/{total}, phone {have["ph"]}, website {have["w"]}, '
               f'pin {have["ll"]}/{total}. Took {round((time.time() - t0) / 60, 1)} min.')
    print(summary, flush=True)
    lines += ['', summary, '']
    if both:
        lines += ['### Marked permanently closed (both sources agree)', '', *[f'- **{c}**: {n}' for c, n in sorted(both)], '']
    if review:
        lines += ['### Possibly closed: one source only, not changed, check by hand', '',
                  *[f'- **{c}**: {n}' for c, n in review], '']
    lines += ['Data: Foursquare Open Source Places © Foursquare Labs, Inc., Apache License 2.0; '
              'Overture Maps Foundation, CDLA-Permissive-2.0.', '']
    if args.report:
        open(args.report, 'w').write('\n'.join(lines))


if __name__ == '__main__':
    main()
