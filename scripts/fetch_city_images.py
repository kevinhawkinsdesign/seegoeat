#!/usr/bin/env python3
"""Store one photo per city: the lead image of the city's Wikipedia article.

Saves img/cities/<slug>.webp (1600 px wide) plus a 600 px card version in img/cities/card/ and sets META[city].img and .ic (credit) in data.js,
so the homepage cards and city heroes load a stored image instead of calling Wikipedia per visit.
Only cities without a stored image are fetched; free-licensed images only.

Usage: python3 scripts/fetch_city_images.py [data.js]
"""
import io, json, os, re, sys, time, urllib.parse, urllib.request
from PIL import Image

sys.path.insert(0, os.path.dirname(__file__))
from fetch_place_images import get_json, http_get, strip_tags, slug

W, QUALITY = 1600, 72
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_meta(path):
    s = open(path, encoding='utf-8').read()
    m = re.search(r'^const META=(\{.*\});\s*$', s, re.M)
    return s, m, json.loads(m.group(1))


def lead_image(title):
    q = urllib.parse.urlencode({'action': 'query', 'format': 'json', 'titles': title, 'redirects': 1,
                                'prop': 'pageimages|pageprops', 'piprop': 'name', 'pilicense': 'free'})
    pages = get_json('https://en.wikipedia.org/w/api.php?' + q, min_gap=0.3).get('query', {}).get('pages', {})
    for p in pages.values():
        if 'missing' in p or 'disambiguation' in p.get('pageprops', {}) or not p.get('pageimage'):
            continue
        name = p['pageimage']
        if re.search(r'flag|coat_of_arms|seal|logo|locator|map|\.svg$', name, re.I):
            continue
        q = urllib.parse.urlencode({'action': 'query', 'format': 'json', 'titles': 'File:' + name,
                                    'prop': 'imageinfo', 'iiprop': 'url|extmetadata', 'iiurlwidth': W})
        info = next(iter(get_json('https://commons.wikimedia.org/w/api.php?' + q, min_gap=0.3)
                         ['query']['pages'].values())).get('imageinfo', [{}])[0]
        url = info.get('thumburl') or info.get('url')
        if not url:
            continue
        meta = info.get('extmetadata', {})
        artist = strip_tags(meta.get('Artist', {}).get('value')) or 'Unknown'
        lic = strip_tags(meta.get('LicenseShortName', {}).get('value'))
        return url, f'Photo: {artist[:80]}' + (f', {lic}' if lic else '') + ', via Wikimedia Commons'
    return None


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else 'data.js'
    s, m, meta = load_meta(path)
    places = json.loads(re.search(r'^const PLACES=(\{.*\});\s*$', s, re.M).group(1))
    done = skipped = 0
    for city in places:
        mt = meta.setdefault(city, {})
        if (mt.get('img') or '').startswith('/img/cities/'):
            continue
        base = city.split('/')[0].strip()
        titles = [t for t in (mt.get('wiki'), base, f"{base}, {mt.get('country', '')}") if t]
        found = None
        for t in titles:
            try:
                found = lead_image(t)
            except Exception as e:
                print(f'{city}: {t}: {e}', flush=True)
            if found:
                break
        if not found:
            print(f'{city}: no free lead image', flush=True)
            skipped += 1
            continue
        url, credit = found
        try:
            raw = http_get(url, timeout=30, binary=True, min_gap=0.3)[0]
            img = Image.open(io.BytesIO(raw)).convert('RGB')
            if img.width < 600 or not (0.5 <= img.width / img.height <= 3):
                print(f'{city}: image too small or odd shape', flush=True)
                skipped += 1
                continue
            if img.width > W:
                img = img.resize((W, round(img.height * W / img.width)), Image.LANCZOS)
            rel = f'img/cities/{slug(city)}.webp'
            os.makedirs(os.path.join(ROOT, 'img/cities'), exist_ok=True)
            img.save(os.path.join(ROOT, rel), 'WEBP', quality=QUALITY, method=6)
            card = img.resize((600, round(img.height * 600 / img.width)), Image.LANCZOS)
            os.makedirs(os.path.join(ROOT, 'img/cities/card'), exist_ok=True)
            card.save(os.path.join(ROOT, 'img/cities/card', os.path.basename(rel)), 'WEBP', quality=70, method=6)
        except Exception as e:
            print(f'{city}: download failed: {e}', flush=True)
            skipped += 1
            continue
        mt['img'], mt['ic'] = '/' + rel, credit
        done += 1
        print(f'{city}: {credit}', flush=True)
    new = 'const META=' + json.dumps(meta, ensure_ascii=False, separators=(',', ':')) + ';'
    s = s[:m.start()] + new + s[m.end():]
    open(path, 'w', encoding='utf-8').write(s)
    print(f'Stored {done} city photos, {skipped} without one.')


if __name__ == '__main__':
    main()
