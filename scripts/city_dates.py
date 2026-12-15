#!/usr/bin/env python3
"""Set META[city].updated to the last date a place was added to or removed from that city.

Walks the git history of the place data (data.js or index.html, whichever holds PLACES
in each commit), compares each city's set of place names with the previous version, and
records the commit date (Barcelona time) whenever the set changed. Edits to existing
places (photos, notes, map details, closed marks) don't count.

Usage: python3 scripts/city_dates.py <data file>    (needs full git history)
"""
import json, subprocess, sys
from datetime import datetime
from zoneinfo import ZoneInfo

FILES = ('data.js', 'index.html')
TZ = ZoneInfo('Europe/Madrid')


def git(*args):
    return subprocess.run(['git', *args], capture_output=True, text=True, check=True).stdout


def places_at(commit):
    for f in FILES:
        try:
            s = subprocess.run(['git', 'show', f'{commit}:{f}'], capture_output=True, text=True).stdout
            i = s.index('const PLACES=') + len('const PLACES=')
            return json.JSONDecoder().raw_decode(s, i)[0]
        except (ValueError, json.JSONDecodeError):
            continue
    return None


def main():
    path = sys.argv[1]
    dates, prev = {}, {}
    for line in git('log', '--reverse', '--format=%H %cI', '--', *FILES).splitlines():
        commit, when = line.split()
        places = places_at(commit)
        if places is None:
            continue
        day = datetime.fromisoformat(when).astimezone(TZ).strftime('%Y-%m-%d')
        cur = {c: tuple(sorted(p['n'] for p in ps)) for c, ps in places.items()}
        for c, names in cur.items():
            if prev.get(c) != names:
                dates[c] = day
        prev = cur

    s = open(path, encoding='utf-8').read()
    start = s.index('const META=') + len('const META=')
    meta, end = json.JSONDecoder().raw_decode(s, start)
    pstart = s.index('const PLACES=') + len('const PLACES=')
    current = json.JSONDecoder().raw_decode(s, pstart)[0]
    today = datetime.now(TZ).strftime('%Y-%m-%d')
    changed = 0
    for c, ps in current.items():
        names = tuple(sorted(p['n'] for p in ps))
        day = dates.get(c, today) if prev.get(c) == names else today  # uncommitted additions/removals count as today
        if c in meta and meta[c].get('updated') != day:
            meta[c]['updated'] = day
            changed += 1
    if changed:
        s = s[:start] + json.dumps(meta, ensure_ascii=False, separators=(',', ':')) + s[end:]
        open(path, 'w', encoding='utf-8').write(s)
    print(f'{changed} cities got a new updated date')
    for c in sorted(current, key=lambda c: meta.get(c, {}).get('updated', ''), reverse=True)[:8]:
        print(' ', meta.get(c, {}).get('updated'), c)


if __name__ == '__main__':
    main()
