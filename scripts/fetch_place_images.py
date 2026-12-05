#!/usr/bin/env python3
"""Fetch, resize and store an image for every place, then record it in PLACES.

Sources, in order:
  1. Wikimedia Commons, via Wikipedia page images (free licences only).
  2. The venue's own share image (og:image), using the website OpenStreetMap lists for it.
  3. A per-category pool of photos (food, bars, hotels, sights): from Pixabay when
     PIXABAY_API_KEY is set, otherwise freely licensed Wikimedia Commons photos.

Images are saved as small WebP files under img/places/. Each place gets
"img" (relative path) and "ic" (credit line). Progress is kept in
img/places/manifest.json, so runs can stop on a time budget and resume.

Usage: python3 scripts/fetch_place_images.py <data file> [--max-minutes N] [--limit N]
"""
import argparse, hashlib, html, io, json, os, re, sys, time, unicodedata
import urllib.parse, urllib.request
from PIL import Image

UA = 'seegoeat-image-bot/1.0 (+https://seegoeat.com)'
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
IMG_DIR = os.path.join(ROOT, 'img', 'places')
MANIFEST = os.path.join(IMG_DIR, 'manifest.json')
MAX_W, QUALITY = 640, 70
POOL_QUERIES = {
    'Food': ['restaurant food plate', 'tapas dish', 'restaurant dining room'],
    'Nightlife': ['cocktail bar interior', 'wine bar', 'cocktail glass'],
    'Places to Stay': ['hotel room interior', 'hotel lobby', 'boutique hotel'],
    'Places to See': ['old town street', 'city skyline', 'historic square'],
}
FREE_LICENCES = ('cc0', 'cc by', 'cc-by', 'public domain', 'pd')
POOL_SIZE = 60

# ---------------------------------------------------------------- data file

def load_places(path):
    s = open(path, encoding='utf-8').read()
    start = s.index('const PLACES=') + len('const PLACES=')
    places, end = json.JSONDecoder().raw_decode(s, start)
    return s, start, end, places

def save_places(path, s, start, end, places):
    s = s[:start] + json.dumps(places, ensure_ascii=False, separators=(',', ':')) + s[end:]
    open(path, 'w', encoding='utf-8').write(s)

# ---------------------------------------------------------------- helpers

def norm(t):
    t = unicodedata.normalize('NFD', t or '')
    t = ''.join(c for c in t if unicodedata.category(c) != 'Mn').lower()
    return re.sub(r'[^a-z0-9]+', ' ', t.replace('&', ' and ')).strip()

STOP = {'the', 'a', 'an', 'cafe', 'bar', 'restaurant', 'and', 'of', 'de', 'la',
        'el', 'le', 'il', 'hotel', 'beach', 'co', 'company'}

def tokens(t):
    return {w for w in norm(t).split() if w not in STOP}

def name_matches(ours, theirs):
    a, b = norm(ours), norm(theirs)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    ta, tb = tokens(ours), tokens(theirs)
    if not ta or not tb:
        return False
    return len(ta & tb) / min(len(ta), len(tb)) >= 0.6

def slug(t):
    return norm(t).replace(' ', '-')[:60] or 'x'

_last = {}
def http_get(url, timeout=15, min_gap=0.0, binary=False, limit=8_000_000):
    host = urllib.parse.urlsplit(url).netloc
    if min_gap:
        wait = _last.get(host, 0) + min_gap - time.time()
        if wait > 0:
            time.sleep(wait)
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'en'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(limit)
            final = r.geturl()
    finally:
        _last[host] = time.time()
    return (data, final) if binary else (data.decode('utf-8', 'replace'), final)

def get_json(url, **kw):
    return json.loads(http_get(url, **kw)[0])

def save_image(raw, rel):
    img = Image.open(io.BytesIO(raw))
    img.load()
    w, h = img.size
    if w < 320 or h < 200 or not (0.4 <= w / h <= 2.8):
        return False
    img = img.convert('RGB')
    if w > MAX_W:
        img = img.resize((MAX_W, round(h * MAX_W / w)), Image.LANCZOS)
    path = os.path.join(IMG_DIR, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    img.save(path, 'WEBP', quality=QUALITY, method=6)
    return True

def strip_tags(t):
    return html.unescape(re.sub(r'<[^>]+>', '', t or '')).strip()

# ---------------------------------------------------------------- sources

def from_wikimedia(name, city):
    q = urllib.parse.urlencode({
        'action': 'query', 'format': 'json', 'generator': 'search',
        'gsrsearch': f'{name} {city}', 'gsrlimit': 3, 'prop': 'pageimages',
        'piprop': 'name', 'pilicense': 'free'})
    pages = get_json('https://en.wikipedia.org/w/api.php?' + q, min_gap=0.2).get('query', {}).get('pages', {})
    for p in sorted(pages.values(), key=lambda p: p.get('index', 99)):
        if not p.get('pageimage') or not name_matches(name, p['title']):
            continue
        q = urllib.parse.urlencode({
            'action': 'query', 'format': 'json', 'titles': 'File:' + p['pageimage'],
            'prop': 'imageinfo', 'iiprop': 'url|extmetadata', 'iiurlwidth': MAX_W})
        info = next(iter(get_json('https://commons.wikimedia.org/w/api.php?' + q, min_gap=0.2)
                         ['query']['pages'].values())).get('imageinfo', [{}])[0]
        url = info.get('thumburl') or info.get('url')
        if not url:
            continue
        meta = info.get('extmetadata', {})
        artist = strip_tags(meta.get('Artist', {}).get('value')) or 'Unknown'
        lic = strip_tags(meta.get('LicenseShortName', {}).get('value'))
        credit = f'Photo: {artist}' + (f', {lic}' if lic else '') + ', via Wikimedia Commons'
        return url, credit
    return None

def from_venue_site(name, city):
    q = urllib.parse.urlencode({'q': f'{name}, {city}', 'format': 'jsonv2',
                                'extratags': 1, 'limit': 3})
    for r in get_json('https://nominatim.openstreetmap.org/search?' + q, min_gap=1.1):
        tags = r.get('extratags') or {}
        site = tags.get('website') or tags.get('contact:website') or tags.get('url')
        if not site or not name_matches(name, r.get('name') or r.get('display_name', '')):
            continue
        if not site.startswith('http'):
            site = 'https://' + site
        page, final = http_get(site, timeout=12, limit=1_500_000)
        m = (re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:image(?::secure_url)?|twitter:image)["\'][^>]*content=["\']([^"\']+)', page, re.I)
             or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:image|twitter:image)["\']', page, re.I))
        if not m:
            continue
        url = urllib.parse.urljoin(final, html.unescape(m.group(1).strip()))
        if re.search(r'logo|icon|favicon|\.svg', url, re.I):
            continue
        return url, 'Photo: ' + urllib.parse.urlsplit(final).netloc.removeprefix('www.')
    return None

def build_pixabay_pool(manifest, key):
    if manifest.get('_pool_src') != 'pixabay':
        manifest['_pool'], manifest['_pool_src'] = {}, 'pixabay'
    pool = manifest['_pool']
    for cat, queries in POOL_QUERIES.items():
        items = pool.get(cat, [])
        seen = {i['img'] for i in items}
        for query in queries:
            if len(items) >= POOL_SIZE:
                break
            q = urllib.parse.urlencode({'key': key, 'q': query, 'image_type': 'photo',
                                        'orientation': 'horizontal', 'safesearch': 'true',
                                        'min_width': 800, 'per_page': 60})
            try:
                hits = get_json('https://pixabay.com/api/?' + q, min_gap=0.7).get('hits', [])
            except Exception as e:
                print('  pixabay search error', query, e)
                continue
            for h in hits:
                rel = f'pool/{slug(cat)}/px{h["id"]}.webp'
                if rel in seen:
                    continue
                try:
                    raw, _ = http_get(h['webformatURL'], binary=True, min_gap=0.2)
                    if save_image(raw, rel):
                        items.append({'img': rel, 'ic': f'Photo: {h.get("user") or "Unknown"} on Pixabay'})
                        seen.add(rel)
                except Exception as e:
                    print('  pool skip', h.get('id'), e)
                if len(items) >= POOL_SIZE:
                    break
        pool[cat] = items
        print(f'pool {cat}: {len(items)} images (Pixabay)')

def build_pool(manifest):
    key = os.environ.get('PIXABAY_API_KEY')
    if key:
        return build_pixabay_pool(manifest, key)
    if manifest.get('_pool_src', 'commons') != 'commons':
        manifest['_pool'] = {}
    manifest['_pool_src'] = 'commons'
    pool = manifest.setdefault('_pool', {})
    for cat, queries in POOL_QUERIES.items():
        items = pool.get(cat, [])
        if len(items) >= POOL_SIZE:
            continue
        seen = {i['img'] for i in items}
        for query in queries:
            q = urllib.parse.urlencode({
                'action': 'query', 'format': 'json', 'generator': 'search',
                'gsrsearch': f'{query} filetype:bitmap', 'gsrnamespace': 6, 'gsrlimit': 50,
                'prop': 'imageinfo', 'iiprop': 'url|size|extmetadata', 'iiurlwidth': MAX_W})
            try:
                pages = get_json('https://commons.wikimedia.org/w/api.php?' + q, min_gap=0.2).get('query', {}).get('pages', {})
            except Exception as e:
                print('  pool search error', query, e)
                continue
            for pg in sorted(pages.values(), key=lambda p: p.get('index', 999)):
                info = (pg.get('imageinfo') or [{}])[0]
                meta = info.get('extmetadata', {})
                lic = strip_tags(meta.get('LicenseShortName', {}).get('value')).lower()
                if not lic.startswith(FREE_LICENCES) or re.search(r'\bn[cd]\b', lic) or info.get('width', 0) < 800:
                    continue
                rel = f'pool/{slug(cat)}/{pg["pageid"]}.webp'
                if rel in seen:
                    continue
                try:
                    raw, _ = http_get(info.get('thumburl') or info['url'], binary=True, min_gap=0.2)
                    if save_image(raw, rel):
                        artist = strip_tags(meta.get('Artist', {}).get('value')) or 'Unknown'
                        items.append({'img': rel, 'ic': f'Photo: {artist}, {meta["LicenseShortName"]["value"]}, via Wikimedia Commons'})
                        seen.add(rel)
                except Exception as e:
                    print('  pool skip', pg.get('title'), e)
                if len(items) >= POOL_SIZE:
                    break
            if len(items) >= POOL_SIZE:
                break
        pool[cat] = items
        print(f'pool {cat}: {len(items)} images')

def from_pool(manifest, city, name, cat):
    items = manifest.get('_pool', {}).get(cat) or manifest.get('_pool', {}).get('Places to See')
    if not items:
        return None
    h = int(hashlib.sha1(f'{city}|{name}'.encode()).hexdigest(), 16)
    return items[h % len(items)]

# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('data_file')
    ap.add_argument('--max-minutes', type=float, default=300)
    ap.add_argument('--limit', type=int, default=0)
    args = ap.parse_args()
    deadline = time.time() + args.max_minutes * 60

    os.makedirs(IMG_DIR, exist_ok=True)
    manifest = json.load(open(MANIFEST)) if os.path.exists(MANIFEST) else {}
    build_pool(manifest)
    pool_ready = any(manifest.get('_pool', {}).values())

    s, start, end, places = load_places(args.data_file)
    done = tried = 0
    stats = {'wikimedia': 0, 'venue': 0, 'pool': 0, 'none': 0}
    for city, entries in places.items():
        for p in entries:
            key = f'{city}|{p["n"]}'
            rec = manifest.get(key)
            # A place with no image is retried only to give it a pool image once a pool exists.
            retry_pool_only = rec is not None and rec.get('src') == 'none' and pool_ready and not rec.get('pool_checked')
            if rec is None or retry_pool_only:
                if time.time() > deadline or (args.limit and tried >= args.limit):
                    continue
                tried += 1
                rec = {'src': 'none'}
                sources = () if retry_pool_only else (('wikimedia', from_wikimedia), ('venue', from_venue_site))
                for src, fn in sources:
                    try:
                        hit = fn(p['n'], city)
                        if hit:
                            raw, _ = http_get(hit[0], binary=True)
                            rel = f'{slug(city)}/{slug(p["n"])}-{hashlib.sha1(key.encode()).hexdigest()[:6]}.webp'
                            if save_image(raw, rel):
                                rec = {'src': src, 'img': rel, 'ic': hit[1]}
                                break
                    except Exception as e:
                        print(f'  {src} error [{city}] {p["n"]}: {e}')
                if rec['src'] == 'none':
                    pooled = from_pool(manifest, city, p['n'], p.get('c'))
                    if pooled:
                        rec = {'src': 'pool', **pooled}
                    rec['pool_checked'] = pool_ready
                manifest[key] = rec
                print(f'{rec["src"]:9} [{city}] {p["n"]}')
                if tried % 50 == 0:
                    json.dump(manifest, open(MANIFEST, 'w'), ensure_ascii=False, indent=0)
            if rec.get('img'):
                p['img'] = '/img/places/' + rec['img']
                p['ic'] = rec['ic']
                done += 1
            stats[rec.get('src', 'none')] = stats.get(rec.get('src', 'none'), 0) + 1

    json.dump(manifest, open(MANIFEST, 'w'), ensure_ascii=False, indent=0)
    save_places(args.data_file, s, start, end, places)
    total = sum(len(v) for v in places.values())
    pending = total - sum(1 for c, e in places.items() for p in e if f'{c}|{p["n"]}' in manifest)
    print(f'\n{done}/{total} places have images; {pending} not yet tried.')
    print('By source:', stats)
    with open(os.environ.get('GITHUB_OUTPUT', os.devnull), 'a') as f:
        f.write(f'pending={pending}\n')

if __name__ == '__main__':
    main()
