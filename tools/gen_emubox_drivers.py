#!/usr/bin/env python3
"""Regenerate app/src/main/assets/emubox-drivers.json from Emubox's driver-registry.json.

Emubox lists driver *sources* (repo + GPU vendor/arch/model metadata + release filters);
moonlator needs installable *packages* (direct asset URL + SHA-256 + meta.json fields).
For every installable source this script picks the newest release that has a compatible
Android driver package, downloads it, verifies the archive against GitHub's digest and
the package's meta.json, rejects OpenGL or glibc-linked libraries that are not
AdrenoTools packages, and records the result.

    GITHUB_TOKEN=... python3 tools/gen_emubox_drivers.py --registry ../Emubox/data/driver-registry.json

Sources already bundled through panvk-drivers.json, archived/component/wrapper sources,
and sources with too many ambiguous assets are skipped. The script exits 1 when no entries
could be produced or a source fails unexpectedly; skipped sources are listed on stdout.
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'emubox-drivers.json')
PROFILES_OUT = os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'source-profiles.json')
PANVK = os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'panvk-drivers.json')
REGISTRY_URL = 'https://raw.githubusercontent.com/mihsian77/Emubox/main/data/driver-registry.json'
PROFILES_URL = 'https://raw.githubusercontent.com/mihsian77/Emubox/main/app/src/main/assets/source-profiles.json'
API = 'https://api.github.com'
VENDORS = ('adreno', 'mali', 'xclipse')
MATURITIES = ('stable', 'beta', 'alpha', 'ci', 'experimental')
ARCHIVE_SUFFIXES = ('.zip', '.adpkg')
# Variants from other platforms / non-driver payloads: Android AdrenoTools packages never end with these.
SKIP_TOKENS = ('linux', 'wayland', 'symbols', 'source', 'magisk', '-ksu')


def http_json(url, token):
    headers = {'User-Agent': 'moonlator-emubox-catalog', 'Accept': 'application/vnd.github+json'}
    if token and url.startswith(API):
        headers['Authorization'] = 'Bearer ' + token
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=40) as r:
        return json.loads(r.read())


def fetch_text(url, token):
    headers = {'User-Agent': 'moonlator-emubox-catalog'}
    if token and url.startswith(API):
        headers['Authorization'] = 'Bearer ' + token
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=40) as r:
        return r.read().decode('utf-8')


def full_repo(entry):
    owner = (entry.get('owner') or '').strip()
    repo = (entry.get('repo') or '').strip()
    if repo.startswith(owner + '/'):
        repo = repo[len(owner) + 1:]
    return owner, repo


def filter_patterns(entry):
    filters = entry.get('filters')
    if not isinstance(filters, dict):
        return []
    if 'default' in filters:
        return list(filters.get('default') or [])
    out = []
    for values in filters.values():
        if isinstance(values, list):
            out.extend(values)
    return out


def asset_candidates(assets, entry, arch=None):
    includes = ((entry.get('asset_includes') or {}).get(arch) if arch else None) or []
    excludes = ((entry.get('asset_excludes') or {}).get(arch) if arch else None) or []
    out = []
    for asset in assets:
        name = asset.get('name', '')
        low = name.lower()
        if not low.endswith(ARCHIVE_SUFFIXES):
            continue
        if any(token in low for token in SKIP_TOKENS):
            continue
        if includes and not any(p.lower() in low for p in includes):
            continue
        if excludes and any(p.lower() in low for p in excludes):
            continue
        out.append(asset)
    return out


def order_candidates(assets, entry, tag):
    """Prefer the release's default build, then all-in-one/universal, then the shortest name.

    Assets that name a GPU series the source does not claim (turnip_a8xx on a 6xx/7xx source)
    are dropped before ordering.
    """
    arches = ' '.join(entry.get('gpu_arch') or []).lower()
    usable = []
    for asset in assets:
        low = asset.get('name', '').lower()
        named = set(re.findall(r'a[678]xx', low))
        if named and not any(n[1:4] in arches for n in named):
            continue
        usable.append(asset)
    if not usable:
        return []
    tag_low = tag.lower()

    def rank(asset):
        stem = asset['name'].lower().rsplit('.', 1)[0]
        is_default = stem == tag_low or stem.endswith('-' + tag_low) or stem.endswith('_' + tag_low)
        generic = any(word in stem for word in ('unified', 'aio', 'universal', 'all'))
        return (0 if is_default else 1 if generic else 2, len(stem), stem)

    return sorted(usable, key=rank)


def pick_release(releases, entry, arch):
    patterns = filter_patterns(entry)
    matched_any = False
    for release in releases:
        if release.get('draft'):
            continue
        searchable = ' '.join(
            [release.get('name') or '', release.get('tag_name') or '']
            + [a.get('name', '') for a in release.get('assets', [])]
        )
        if patterns and not any(p.lower() in searchable.lower() for p in patterns):
            continue
        candidates = asset_candidates(release.get('assets', []), entry, arch)
        if candidates:
            candidates = order_candidates(candidates, entry, release.get('tag_name') or '')
            if candidates:
                return release, candidates, False
        matched_any = matched_any or bool(patterns)
    if matched_any:
        return None, [], True
    return None, [], False


def safe_slug(text, limit=48):
    slug = re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')
    return slug[:limit].strip('-') or 'driver'


_download_locks = {}
_download_locks_guard = threading.Lock()


def download(url, path):
    with _download_locks_guard:
        lock = _download_locks.setdefault(path, threading.Lock())
    with lock:
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        req = urllib.request.Request(url, headers={'User-Agent': 'moonlator-emubox-catalog'})
        with urllib.request.urlopen(req, timeout=300) as r, open(path + '.part', 'wb') as out:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                out.write(chunk)
        os.replace(path + '.part', path)


def starts_with_elf(z, name):
    with z.open(name) as f:
        return f.read(4) == b'\x7fELF'


def contains_ascii(z, name, needle):
    tail = b''
    with z.open(name) as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                return False
            if needle in tail + chunk:
                return True
            tail = chunk[-(len(needle) - 1):]


def read_package(path):
    """Returns (ok, meta, problems). Mirrors what AdrenotoolsManager.installDriver accepts."""
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        return False, {}, ['not a zip archive']
    with archive as z:
        names = set(z.namelist())
        meta_paths = [n for n in ('meta.json', 'android/meta.json') if n in names]
        if not meta_paths:
            return False, {}, ['no meta.json']
        try:
            meta = json.loads(z.read(meta_paths[0]))
        except Exception as e:
            return False, {}, ['meta.json is not valid JSON: %s' % e]
        library = (meta.get('libraryName') or '').strip()
        if not library:
            return False, meta, ['meta.json has no libraryName']
        base = os.path.dirname(meta_paths[0])
        wanted = os.path.join(base, library) if base else library
        if wanted not in names and library not in names:
            return False, meta, ['libraryName %s is not in the package' % library]
        actual = wanted if wanted in names else library
        base_name = os.path.basename(actual).lower()
        open_gl = (base_name == 'libgl.so' or base_name.startswith('libgl.so.')
                   or base_name.startswith('libgl_') or base_name.startswith('libegl')
                   or base_name.startswith('libgles') or base_name.startswith('libgallium'))
        if open_gl:
            return False, meta, ['not an Android AdrenoTools driver (OpenGL library: %s)' % os.path.basename(actual)]
        if starts_with_elf(z, actual) and contains_ascii(z, actual, b'libc.so.6'):
            return False, meta, ['not an Android AdrenoTools driver (Linux/glibc runtime library)']
    return True, meta, []


def build_job(entry, arch_variant, release, assets, token, cache):
    owner, repo = full_repo(entry)
    full = owner + '/' + repo
    tag = release.get('tag_name') or ''
    problems = []
    for asset in assets:
        name = asset['name']
        safe_tag = safe_slug(tag)
        path = os.path.join(cache, safe_slug(owner + '-' + repo, 80), safe_tag, safe_slug(name, 90) + '.pkg')
        try:
            download(asset['browser_download_url'], path)
        except Exception as e:
            problems.append('%s: download failed: %s' % (name, e))
            continue
        digest = hashlib.sha256(open(path, 'rb').read()).hexdigest()
        expected = (asset.get('digest') or '').removeprefix('sha256:')
        if expected and expected.lower() != digest:
            problems.append('%s: sha256 does not match GitHub digest' % name)
            continue
        ok, meta, package_problems = read_package(path)
        if not ok:
            problems.append('%s: %s' % (name, '; '.join(package_problems)))
            continue
        return [{
            'asset': asset,
            'sha256': digest,
            'meta': meta,
            'arch': arch_variant,
            'tag': tag,
            'prerelease': bool(release.get('prerelease')),
            'publishedAt': release.get('published_at') or '',
            'repository': full,
        }], problems
    return [], problems


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--registry', default=REGISTRY_URL, help='Emubox driver-registry.json path or URL')
    parser.add_argument('--profiles', default=PROFILES_URL, help='Emubox source-profiles.json path or URL')
    parser.add_argument('--cache', default='emubox-pkgs', help='directory for downloaded packages')
    parser.add_argument('--max-assets', type=int, default=5, help='skip a source whose release has more candidates than this')
    parser.add_argument('--only', action='append', default=[], help='only process this Emubox source id (repeatable)')
    parser.add_argument('--out', default=OUT, help='output catalog JSON path')
    parser.add_argument('--profiles-out', default=PROFILES_OUT, help='output source-profiles JSON path')
    parser.add_argument('--manifest', default='', help='optional catalog manifest JSON path (relative paths are recorded)')
    parser.add_argument('--source-commit', default='', help='Emubox commit SHA recorded in the manifest')
    parser.add_argument('--skip-ids-file', default='', help='JSON file with sourceIds already bundled elsewhere')
    args = parser.parse_args()
    token = os.environ.get('GITHUB_TOKEN', '')
    os.makedirs(args.cache, exist_ok=True)

    registry = json.loads(open(args.registry, encoding='utf-8').read()) if os.path.isfile(args.registry) else json.loads(fetch_text(args.registry, token))
    profiles_text = open(args.profiles, encoding='utf-8').read() if os.path.isfile(args.profiles) else fetch_text(args.profiles, token)

    panvk_ids = set()
    if os.path.isfile(PANVK):
        panvk_ids = {e.get('id') for e in json.load(open(PANVK, encoding='utf-8')).get('entries', [])}
    if args.skip_ids_file and os.path.isfile(args.skip_ids_file):
        skip_data = json.load(open(args.skip_ids_file, encoding='utf-8'))
        panvk_ids.update(skip_data.get('sourceIds', []) if isinstance(skip_data, dict) else skip_data)

    sources = []
    skipped = []
    for entry in registry.get('repositories', []):
        sid = entry.get('id', '')
        if args.only and sid not in args.only:
            continue
        if entry.get('driver_type') in ('component', 'companion', 'wrapper') or entry.get('archived'):
            continue
        if entry.get('gpu_vendor') not in VENDORS:
            continue
        if entry.get('package_format') not in ('adpkg', 'zip'):
            continue
        if (entry.get('target_emulator') or 'generic') not in ('generic', 'winlator'):
            continue
        if sid in panvk_ids:
            skipped.append((sid, 'already bundled in panvk-drivers.json'))
            continue
        sources.append(entry)

    planned = []  # (entry, arch_variant, release, assets)
    for entry in sources:
        sid = entry.get('id', '')
        owner, repo = full_repo(entry)
        if not owner or not repo:
            skipped.append((sid, 'missing owner/repo'))
            continue
        try:
            releases = http_json('%s/repos/%s/%s/releases?per_page=20' % (API, urllib.parse.quote(owner), urllib.parse.quote(repo)), token)
        except Exception as e:
            skipped.append((sid, 'releases lookup failed: %s' % e))
            continue
        if not isinstance(releases, list) or not releases:
            skipped.append((sid, 'no releases'))
            continue
        time.sleep(0.1)

        arches = entry.get('gpu_arch') or []
        # A source whose release assets differ per GPU series (Banners-Turnip A8xx vs default)
        # is split into one entry per series so the catalog never offers the wrong variant.
        variant_arches = []
        if entry.get('asset_includes') or entry.get('asset_excludes'):
            variant_arches = [a for a in arches if isinstance(a, str)]
        variants = variant_arches or [None]
        for arch in variants:
            release, assets, filtered_only = pick_release(releases, entry, arch)
            if release is None:
                skipped.append((sid + ('/' + arch if arch else ''), 'no matching release with compatible assets'))
                continue
            if len(assets) > args.max_assets:
                skipped.append((sid + ('/' + arch if arch else ''), 'too many candidate assets (%d)' % len(assets)))
                continue
            names = ' '.join(a.get('name', '').lower() for a in assets)
            if entry.get('gpu_vendor') == 'mali' and ('xclipse' in names or 'radv' in names):
                skipped.append((sid, 'asset looks like Xclipse RADV although registry marks it Mali'))
                continue
            planned.append((entry, arch, release, assets))

    # Download/validate packages in parallel; order is restored from planned afterwards.
    results_by_key = {}
    problems_by_key = {}
    workers = 6
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {}
        for idx, (entry, arch, release, assets) in enumerate(planned):
            futures[pool.submit(build_job, entry, arch, release, assets, token, args.cache)] = (idx, entry, arch, release)
        for future in concurrent.futures.as_completed(futures):
            idx, entry, arch, release = futures[future]
            try:
                res, probs = future.result()
            except Exception as e:
                res, probs = [], ['job failed: %s' % e]
            results_by_key[idx] = res
            problems_by_key[idx] = probs

    entries = []
    for idx, (entry, arch, release, assets) in enumerate(planned):
        sid = entry.get('id', '')
        owner, repo = full_repo(entry)
        res = results_by_key.get(idx, [])
        probs = problems_by_key.get(idx, [])
        if probs:
            print('  ! %s: %s' % (sid + ('/' + arch if arch else ''), '; '.join(probs)))
        if not res:
            skipped.append((sid + ('/' + arch if arch else ''), 'no installable package (package validation failed)'))
            continue
        item = res[0]
        asset = item['asset']
        meta = item['meta']
        label = entry.get('name') or sid
        if arch:
            label = '%s (%s)' % (label, arch)
        maturity = entry.get('maturity')
        if maturity not in MATURITIES:
            maturity = 'experimental'
        entries.append({
            'id': sid + ('-' + safe_slug(arch, 12) if arch else ''),
            'sourceId': sid,
            'name': label,
            'repository': item['repository'],
            'url': asset['browser_download_url'],
            'assetName': asset['name'],
            'fileSize': asset.get('size', 0),
            'sha256': item['sha256'],
            'driverName': meta.get('name', ''),
            'driverVersion': meta.get('driverVersion', ''),
            'libraryName': meta.get('libraryName', ''),
            'minApi': meta.get('minApi'),
            'tag': item['tag'],
            'prerelease': item['prerelease'],
            'publishedAt': item['publishedAt'],
            'gpuVendor': entry.get('gpu_vendor'),
            'gpuArch': [arch] if arch else list(entry.get('gpu_arch') or []),
            'gpuModels': list(entry.get('gpu_models') or []),
            'frontend': entry.get('frontend'),
            'driverType': entry.get('driver_type'),
            'packageFormat': entry.get('package_format'),
            'maturity': maturity,
            'stars': entry.get('stars') or 0,
            'description': entry.get('description') or '',
            'notes': entry.get('notes') or '',
            'profileId': sid,
        })

    # Arch variants can resolve to the same archive (Banner serves one zip for 6xx and 7xx).
    # Different Emubox sources can also point at byte-identical packages (same sha256); keep one
    # installable entry so apps that reject duplicate driver names do not see the same driver twice.
    def merge_metadata(keep, other):
        keep['gpuArch'] = sorted(set(keep['gpuArch']) | set(other['gpuArch']))
        keep['gpuModels'] = sorted(set(keep['gpuModels']) | set(other['gpuModels']))
        keep['stars'] = max(keep.get('stars') or 0, other.get('stars') or 0)
        keep['name'] = re.sub(r' \([^()]+\)$', '', keep['name'])

    merged, by_url, by_sha = [], {}, {}
    for e in entries:
        prev = by_url.get(e['url']) or by_sha.get(e['sha256'])
        if prev is None:
            by_url[e['url']] = e
            by_sha[e['sha256']] = e
            merged.append(e)
            continue
        same_url = e['url'] == prev['url']
        if not same_url and (e.get('stars') or 0) > (prev.get('stars') or 0):
            merge_metadata(e, prev)
            merged[merged.index(prev)] = e
            by_url.pop(prev['url'], None)
            by_url[e['url']] = e
            by_sha[e['sha256']] = e
            skipped.append((prev['id'], 'duplicate package of %s (same sha256)' % e['id']))
            continue
        if not same_url:
            skipped.append((e['id'], 'duplicate package of %s (same sha256)' % prev['id']))
        merge_metadata(prev, e)
        by_url.setdefault(e['url'], prev)
        by_sha.setdefault(e['sha256'], prev)
    entries = merged

    entries.sort(key=lambda e: (e['gpuVendor'], e['sourceId'], e['id']))
    schema_version = 1
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    source_updated = registry.get('updated_at', '')
    out = {
        'schemaVersion': schema_version,
        'description': '由 tools/gen_emubox_drivers.py 从 Emubox driver-registry.json 生成的驱动目录：直链 + sha256 + GPU/成熟度元数据。不要手改条目字段。',
        'source': 'mihsian77/Emubox data/driver-registry.json',
        'sourceUpdatedAt': source_updated,
        'generatedAt': now_utc,
        'updated': now_utc[:10],
        'entries': entries,
    }
    out_path = args.out
    profiles_path = args.profiles_out
    write_profiles = bool(args.profiles and not args.only)
    old_out = None
    if os.path.isfile(out_path):
        try:
            old_out = json.load(open(out_path, encoding='utf-8'))
        except Exception:
            old_out = None
    profiles_same = True
    if write_profiles and os.path.isfile(profiles_path):
        profiles_same = open(profiles_path, encoding='utf-8').read() == profiles_text
    payload_same = bool(
        old_out and old_out.get('schemaVersion') == schema_version
        and old_out.get('sourceUpdatedAt') == source_updated
        and old_out.get('entries') == entries and profiles_same
    )
    if payload_same:
        # Keep generatedAt untouched so scheduled runs do not create no-op commits.
        print('catalog unchanged')
    else:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, 'w', encoding='utf-8') as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
            f.write('\n')
        if write_profiles:
            os.makedirs(os.path.dirname(os.path.abspath(profiles_path)), exist_ok=True)
            with open(profiles_path, 'w', encoding='utf-8') as f:
                f.write(profiles_text)
    if args.manifest and not args.only:
        manifest_path = args.manifest
        manifest_dir = os.path.dirname(os.path.abspath(manifest_path))
        os.makedirs(manifest_dir, exist_ok=True)
        old_manifest = None
        if os.path.isfile(manifest_path):
            try:
                old_manifest = json.load(open(manifest_path, encoding='utf-8'))
            except Exception:
                old_manifest = None
        if old_manifest and payload_same:
            pass
        else:
            def sha256_file(path):
                return hashlib.sha256(open(path, 'rb').read()).hexdigest()
            file_generated_at = (old_out.get('generatedAt') or out['generatedAt']) if payload_same and old_out else out['generatedAt']
            manifest = {
                'schemaVersion': 1,
                'generatedAt': file_generated_at,
                'source': {
                    'repository': 'mihsian77/Emubox',
                    'registryPath': 'data/driver-registry.json',
                    'registryCommit': args.source_commit,
                    'registryUpdatedAt': source_updated,
                },
                'drivers': {
                    'path': os.path.relpath(out_path, manifest_dir).replace(os.sep, '/'),
                    'entries': len(entries),
                    'sha256': sha256_file(out_path),
                    'generatedAt': file_generated_at,
                    'sourceUpdatedAt': source_updated,
                },
                'profiles': {
                    'path': os.path.relpath(profiles_path, manifest_dir).replace(os.sep, '/'),
                    'sha256': sha256_file(profiles_path),
                },
            }
            with open(manifest_path, 'w', encoding='utf-8') as f:
                json.dump(manifest, f, ensure_ascii=False, indent=1)
                f.write('\n')
    print('%d entries from %d planned source variants, %d entries without a valid package' % (
        len(entries), len(planned), sum(1 for v in results_by_key.values() if not v)))
    for sid, reason in skipped:
        print('  skip %s: %s' % (sid, reason))
    sys.exit(0 if entries else 1)


if __name__ == '__main__':
    main()