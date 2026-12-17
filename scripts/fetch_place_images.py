#!/usr/bin/env python3
"""Fetch, resize and store an image for every place, then record it in PLACES.

Sources, in order:
  1. Wikimedia Commons, via Wikipedia page images (free licences only).
  2. The venue's own share image (og:image), using the website OpenStreetMap lists for it
     (one Overpass query per city, matched to places by name).
  3. A per-category pool of photos (food, bars, hotels, sights): from Pixabay when
     PIXABAY_API_KEY is set, otherwise freely licensed Wikimedia Commons photos.

Images are saved as small WebP files under img/places/. Each place gets
"img" (relative path) and "ic" (credit line). Progress is kept in
img/places/manifest.json, so runs can stop on a time budget and resume.

Usage: python3 scripts/fetch_place_images.py <data file> [--max-minutes N] [--limit N]
"""
import argparse, hashlib, html, io, json, os, re, sys, threading, time, unicodedata
import urllib.error
from concurrent.futures import ThreadPoolExecutor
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

_next_slot, _slot_lock = {}, threading.Lock()
def http_get(url, timeout=15, min_gap=0.0, binary=False, limit=8_000_000, data=None):
    if min_gap:
        host = urllib.parse.urlsplit(url).netloc
        with _slot_lock:
            slot = max(time.time(), _next_slot.get(host, 0))
            _next_slot[host] = slot + min_gap
        time.sleep(max(0, slot - time.time()))
    req = urllib.request.Request(url, data=data, headers={'User-Agent': UA, 'Accept-Language': 'en'})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read(limit)
                final = r.geturl()
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 3:
                raise
            time.sleep(int(e.headers.get('Retry-After') or 0) or 10 * 2 ** attempt)
    return (body, final) if binary else (body.decode('utf-8', 'replace'), final)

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
    pages = get_json('https://en.wikipedia.org/w/api.php?' + q, min_gap=0.5).get('query', {}).get('pages', {})
    for p in sorted(pages.values(), key=lambda p: p.get('index', 99)):
        if not p.get('pageimage') or not name_matches(name, p['title']):
            continue
        q = urllib.parse.urlencode({
            'action': 'query', 'format': 'json', 'titles': 'File:' + p['pageimage'],
            'prop': 'imageinfo', 'iiprop': 'url|extmetadata', 'iiurlwidth': MAX_W})
        info = next(iter(get_json('https://commons.wikimedia.org/w/api.php?' + q, min_gap=0.5)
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

def load_coords(s):
    start = s.index('const COORDS=')
    block = s[start:s.index('const REGIONS', start)]
    return {m.group(1): (float(m.group(2)), float(m.group(3))) for m in
            re.finditer(r'["\']([^"\']+)["\']\s*:\s*\[\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\]', block)}

def city_websites(city, coords, radius=25000):
    """All named OpenStreetMap places with a website near the city, as [(name, url)]."""
    if city not in coords:
        return []
    lat, lon = coords[city]
    query = (f'[out:json][timeout:180];nwr(around:{radius},{lat},{lon})[name]'
             f'[~"^(website|contact:website|url)$"~"."];out tags;')
    for attempt in range(4):
        try:
            body, _ = http_get('https://overpass-api.de/api/interpreter', timeout=200, min_gap=1.0,
                               data=urllib.parse.urlencode({'data': query}).encode(), limit=60_000_000)
            out = []
            for el in json.loads(body).get('elements', []):
                t = el.get('tags', {})
                site = t.get('website') or t.get('contact:website') or t.get('url')
                if site:
                    out.append((t['name'], site))
            return out
        except Exception as e:
            print(f'  overpass retry {attempt + 1} [{city}]: {e}')
            time.sleep(15 * (attempt + 1))
    return []

def index_websites(pairs):
    by_token = {}
    for name, site in pairs:
        for t in tokens(name) or {norm(name)}:
            by_token.setdefault(t, []).append((name, site))
    return by_token


# Words too common to tie a place to a website on their own ("Fred's Kitchen" must not match
# grahamskitchen.amsterdam), and sites whose share image is never a photo of one venue.
GENERIC = STOP | {'kitchen', 'bar', 'bars', 'cafe', 'coffee', 'restaurant', 'restaurante', 'ristorante',
                  'hotel', 'hostel', 'club', 'house', 'casa', 'food', 'wine', 'pizza', 'pizzeria', 'bakery',
                  'brunch', 'grill', 'tapas', 'bistro', 'brasserie', 'pub', 'museum', 'museu', 'museo',
                  'park', 'parc', 'parque', 'beach', 'platja', 'playa', 'market', 'mercat', 'mercado',
                  'street', 'carrer', 'calle', 'rue', 'passeig', 'avenue', 'avinguda', 'plaza', 'placa',
                  'del', 'della', 'des', 'du', 'les', 'los', 'las', 'els', 'van', 'het', 'und', 'y', 'i',
                  'new', 'old', 'grand', 'little', 'shop', 'store', 'spa', 'rooftop', 'lounge', 'kitchens'}
NOT_VENUE_SITES = ('barcelona.cat', 'gencat.cat', 'gov', 'gob.', 'gouv.', 'booking.', 'tripadvisor.',
                   'facebook.', 'instagram.', 'google.', 'yelp.', 'thefork.', 'privateaser.', 'wikipedia.',
                   'linktr.ee', 'ubereats.', 'deliveroo.', 'just-eat.', 'glovoapp.')

def distinctive(name, city=''):
    city_words = set(norm(city).split())
    return {t for t in tokens(name) if len(t) >= 3 and t not in GENERIC and t not in city_words}

def site_fits(name, city, netloc):
    """True when the website's domain names this place: one of its distinctive words is in it."""
    host = netloc.lower().removeprefix('www.')
    if any(bad in host for bad in NOT_VENUE_SITES):
        return False
    flat = re.sub(r'[^a-z0-9]', '', norm(host))
    words = distinctive(name, city)
    return bool(words) and any(w in flat for w in words)

def from_venue_site(name, by_token, city=''):
    candidates = {c for t in (tokens(name) or {norm(name)}) for c in by_token.get(t, [])}
    for osm_name, site in sorted(candidates, key=lambda c: norm(c[0]) != norm(name)):
        if not name_matches(name, osm_name) or not (distinctive(name, city) & distinctive(osm_name, city)):
            continue
        if not site.startswith('http'):
            site = 'https://' + site
        page, final = http_get(site, timeout=12, limit=1_500_000)
        m = (re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:image(?::secure_url)?|twitter:image)["\'][^>]*content=["\']([^"\']+)', page, re.I)
             or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:image|twitter:image)["\']', page, re.I))
        if not m:
            return None
        if not site_fits(name, city, urllib.parse.urlsplit(final).netloc):
            continue
        url = urllib.parse.urljoin(final, html.unescape(m.group(1).strip()))
        if re.search(r'logo|icon|favicon|\.svg', url, re.I):
            return None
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
    coords = load_coords(s)

    def needs_work(city, p):
        rec = manifest.get(f'{city}|{p["n"]}')
        # Retry a place with no image once a pool exists, and a pool-photo place whose
        # Wikipedia lookup never completed (e.g. rate-limited), in case it has a real photo.
        return (rec is None
                or (rec.get('src') == 'none' and pool_ready and not rec.get('pool_checked'))
                or (rec.get('src') == 'pool' and not rec.get('wiki_checked')))

    def resolve(city, p, by_token):
        key = f'{city}|{p["n"]}'
        pool_only = key in manifest
        old = manifest.get(key, {})
        if old.get('src') == 'pool':
            sources = (('wikimedia', lambda: from_wikimedia(p['n'], city)),)
        elif pool_only:
            sources = ()
        else:
            sources = (('wikimedia', lambda: from_wikimedia(p['n'], city)),
                       ('venue', lambda: from_venue_site(p['n'], by_token, city)))
        rec, wiki_checked = {'src': 'none'}, False
        for src, fn in sources:
            try:
                hit = fn()
                if src == 'wikimedia':
                    wiki_checked = True
                if hit:
                    raw, _ = http_get(hit[0], binary=True)
                    rel = f'{slug(city)}/{slug(p["n"])}-{hashlib.sha1(key.encode()).hexdigest()[:6]}.webp'
                    if save_image(raw, rel):
                        rec = {'src': src, 'img': rel, 'ic': hit[1]}
                        break
            except Exception as e:
                print(f'  {src} error [{city}] {p["n"]}: {e}')
        if rec['src'] == 'none' and old.get('src') == 'pool':
            rec = dict(old)
        elif rec['src'] == 'none':
            pooled = from_pool(manifest, city, p['n'], p.get('c'))
            if pooled:
                rec = {'src': 'pool', **pooled}
            rec['pool_checked'] = pool_ready
        if wiki_checked or old.get('wiki_checked'):
            rec['wiki_checked'] = True
        return key, rec

    todo = {c: [p for p in e if needs_work(c, p)] for c, e in places.items()}
    todo = {c: ps for c, ps in todo.items() if ps}
    if args.limit:
        left, trimmed = args.limit, {}
        for c, ps in todo.items():
            if left <= 0:
                break
            trimmed[c], left = ps[:left], left - len(ps[:left])
        todo = trimmed
    print(f'{sum(map(len, todo.values()))} places to try across {len(todo)} cities')

    # Overpass lookups (two at a time) run ahead of the image work.
    with ThreadPoolExecutor(2) as osm, ThreadPoolExecutor(12) as work:
        sites = {c: osm.submit(city_websites, c, coords) if any(c + '|' + p['n'] not in manifest for p in ps) else None
                 for c, ps in todo.items()}
        for city, ps in todo.items():
            if time.time() > deadline:
                print('Time budget reached; the next run continues from here.')
                break
            by_token = index_websites(sites[city].result()) if sites[city] else {}
            counts = {}
            for key, rec in work.map(lambda p: resolve(city, p, by_token), ps):
                manifest[key] = rec
                counts[rec['src']] = counts.get(rec['src'], 0) + 1
            print(f'{city}: {len(ps)} tried, {counts}')
            json.dump(manifest, open(MANIFEST, 'w'), ensure_ascii=False, indent=0)
        for f in sites.values():
            if f:
                f.cancel()

    done = 0
    stats = {'wikimedia': 0, 'venue': 0, 'pool': 0, 'none': 0}
    for city, entries in places.items():
        for p in entries:
            rec = manifest.get(f'{city}|{p["n"]}')
            if not rec:
                continue
            if rec.get('img'):
                p['img'] = '/img/places/' + rec['img']
                p['ic'] = rec['ic']
                done += 1
            stats[rec['src']] = stats.get(rec['src'], 0) + 1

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
