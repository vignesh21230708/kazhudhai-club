"""
KAZHUDHAI CLUB — scripts/build_crazygames.py
Generates an isolated static CrazyGames HTML5 bundle at:

    dist/crazygames/

Guarantees:
- Never modifies or overwrites anything in frontend/.
- Keeps ALL local asset paths strictly relative (zero root-relative '/...' paths).
- Excludes service-worker.js, manifest.json, and .well-known/assetlinks.json.
- Injects CrazyGames platform config targeting https://kazhudhai-club.onrender.com
  and the official CrazyGames HTML5 SDK v3 script tag.
- Validates the generated bundle for missing files, excluded files, and root-relative paths.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT_DIR / 'frontend'
OUTPUT_DIR = ROOT_DIR / 'dist' / 'crazygames'

DEFAULT_BACKEND_URL = 'https://kazhudhai-club.onrender.com'
CRAZYGAMES_SDK_V3_URL = 'https://sdk.crazygames.com/crazygames-sdk-v3.js'

EXCLUDED_TOP_LEVEL = frozenset({
    'manifest.json',
    'service-worker.js',
    '.well-known',
    '_headers',
})


def _transform_index_html(html: str, backend_url: str) -> str:
    """Transform frontend/index.html for isolated CrazyGames hosting."""
    # 1. Remove PWA manifest link
    html = re.sub(
        r'[ \t]*<link\s+rel=["\']manifest["\'][^>]*>\r?\n?',
        '',
        html,
        flags=re.IGNORECASE,
    )

    # 2. Remove service worker registration script block
    html = re.sub(
        r'[ \t]*<script>\s*if\s*\(\s*[\'"]serviceWorker[\'"]\s+in\s+navigator\s*\).*?</script>\r?\n?',
        '',
        html,
        flags=re.DOTALL | re.IGNORECASE,
    )

    # 3. Remove external CDN fallback for Socket.IO? Keep bundled local socket.io.min.js intact.
    #    The existing inline fallback only fires if local js/lib/socket.io.min.js fails.

    # 4. Inject CrazyGames platform config + official SDK v3 script tag inside <head>
    clean_backend = backend_url.strip().rstrip('/')
    injection = (
        '  <!-- CrazyGames Platform Config & Official HTML5 SDK v3 -->\n'
        '  <script>\n'
        '    window.KAZHUDHAI_PLATFORM_CONFIG = {\n'
        "      platform: 'crazygames',\n"
        f"      backendUrl: '{clean_backend}',\n"
        '      disableChat: false,\n'
        f"      sdkUrl: '{CRAZYGAMES_SDK_V3_URL}',\n"
        '    };\n'
        '  </script>\n'
        f'  <script src="{CRAZYGAMES_SDK_V3_URL}"></script>\n'
    )

    if '</head>' not in html:
        raise ValueError('index.html is missing closing </head> tag')
    html = html.replace('</head>', injection + '</head>', 1)

    # 5. Inject pure client-side OfflineEngine strictly BEFORE offline-client.js
    #    (CrazyGames bundle only; standalone website & Android TWA HTML remain untouched)
    offline_client_tag = '<script src="js/game/offline-client.js"></script>'
    offline_engine_tag = '<script src="js/game/offline-engine.js"></script>'
    if offline_client_tag not in html:
        raise ValueError('index.html is missing offline-client.js script tag')
    if offline_engine_tag not in html:
        html = html.replace(
            offline_client_tag,
            f'{offline_engine_tag}\n  {offline_client_tag}',
            1,
        )

    return html


def _copy_frontend_assets(src_dir: Path, dst_dir: Path, backend_url: str) -> list[Path]:
    """Copy allowed frontend files into dist/crazygames/."""
    copied: list[Path] = []
    for root, dirs, files in os.walk(src_dir):
        rel_root = Path(root).relative_to(src_dir)
        # Skip excluded top-level directories (.well-known)
        if rel_root == Path('.'):
            dirs[:] = [d for d in dirs if d not in EXCLUDED_TOP_LEVEL]
        target_root = dst_dir / rel_root
        target_root.mkdir(parents=True, exist_ok=True)

        for fname in sorted(files):
            if rel_root == Path('.') and fname in EXCLUDED_TOP_LEVEL:
                continue
            src_file = Path(root) / fname
            dst_file = target_root / fname
            if rel_root == Path('.') and fname == 'index.html':
                raw_html = src_file.read_text(encoding='utf-8')
                transformed = _transform_index_html(raw_html, backend_url)
                dst_file.write_text(transformed, encoding='utf-8')
            else:
                shutil.copy2(src_file, dst_file)
            copied.append(dst_file)
    return copied


def validate_bundle(bundle_dir: Path, backend_url: str) -> list[str]:
    """Validate generated CrazyGames bundle and return a list of errors (empty = PASS)."""
    errors: list[str] = []

    if not bundle_dir.exists():
        return [f'Bundle directory missing: {bundle_dir}']

    # Excluded PWA / TWA files must not exist
    for forbidden in EXCLUDED_TOP_LEVEL:
        if (bundle_dir / forbidden).exists():
            errors.append(f'Forbidden PWA/TWA artifact present: {forbidden}')

    index_path = bundle_dir / 'index.html'
    if not index_path.exists():
        errors.append('Missing index.html in bundle')
        return errors

    html = index_path.read_text(encoding='utf-8')

    if 'manifest.json' in html:
        errors.append('index.html still references manifest.json')
    if 'service-worker.js' in html or 'serviceWorker' in html:
        errors.append('index.html still registers or references service-worker.js')
    if CRAZYGAMES_SDK_V3_URL not in html:
        errors.append('index.html is missing official CrazyGames SDK v3 script tag')
    clean_backend = backend_url.strip().rstrip('/')
    if clean_backend not in html:
        errors.append(f'index.html is missing backendUrl: {clean_backend}')

    # Validate all local href/src attributes in index.html are relative and exist
    attr_pattern = re.compile(r'\b(?:href|src)=["\']([^"\']+)["\']', re.IGNORECASE)
    for match in attr_pattern.finditer(html):
        ref = match.group(1).strip()
        if ref.startswith(('http://', 'https://', 'data:', '#')):
            continue
        if ref.startswith('/'):
            errors.append(f'Absolute root-relative path found in index.html: {ref}')
            continue
        clean_ref = ref.split('?', 1)[0].split('#', 1)[0]
        if clean_ref and not (bundle_dir / clean_ref).exists():
            errors.append(f'Referenced local asset missing in bundle: {clean_ref}')

    # Validate CSS url(...) references are relative and exist
    css_url_pattern = re.compile(r'url\(["\']?([^"\')]+)["\']?\)', re.IGNORECASE)
    for css_file in sorted((bundle_dir / 'css').glob('*.css')):
        css_text = css_file.read_text(encoding='utf-8')
        for match in css_url_pattern.finditer(css_text):
            ref = match.group(1).strip()
            if ref.startswith(('http://', 'https://', 'data:', '#')):
                continue
            if ref.startswith('/'):
                errors.append(f'Absolute root-relative url() in {css_file.name}: {ref}')
                continue
            clean_ref = ref.split('?', 1)[0].split('#', 1)[0]
            if clean_ref and not (css_file.parent / clean_ref).resolve().exists():
                errors.append(f'Missing CSS asset referenced in {css_file.name}: {clean_ref}')

    # Ensure critical JS files exist
    for required_js in (
        'js/utils/platform.js',
        'js/utils/storage.js',
        'js/utils/sound.js',
        'js/game/offline-engine.js',
        'js/game/offline-client.js',
        'js/game/online-client.js',
        'js/game/voice-client.js',
        'js/ui/menu.js',
        'js/ui/table.js',
        'js/main.js',
        'js/lib/socket.io.min.js',
    ):
        if not (bundle_dir / required_js).exists():
            errors.append(f'Missing required script: {required_js}')

    # Ensure offline-engine.js is loaded exactly once and strictly BEFORE offline-client.js
    engine_tag = 'js/game/offline-engine.js'
    client_tag = 'js/game/offline-client.js'
    engine_occurrences = html.count(engine_tag)
    if engine_occurrences != 1:
        errors.append(f'Expected exactly 1 {engine_tag} reference in index.html, found {engine_occurrences}')
    else:
        eng_idx = html.find(engine_tag)
        cli_idx = html.find(client_tag)
        if cli_idx != -1 and eng_idx >= cli_idx:
            errors.append(f'{engine_tag} must load before {client_tag}')

    # Check total size stays well under CrazyGames 20 MB mobile limit
    total_bytes = sum(p.stat().st_size for p in bundle_dir.rglob('*') if p.is_file())
    if total_bytes > 20 * 1024 * 1024:
        errors.append(f'Bundle exceeds 20 MB mobile homepage limit: {total_bytes} bytes')

    return errors


def build_crazygames(backend_url: str = DEFAULT_BACKEND_URL, output_dir: Path = OUTPUT_DIR) -> tuple[int, int, list[str]]:
    """Build dist/crazygames/ from scratch and return (file_count, total_bytes, errors)."""
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    copied = _copy_frontend_assets(FRONTEND_DIR, output_dir, backend_url)
    total_bytes = sum(p.stat().st_size for p in copied if p.is_file())
    errors = validate_bundle(output_dir, backend_url)
    return len(copied), total_bytes, errors


def main() -> int:
    backend_url = os.environ.get('CRAZYGAMES_BACKEND_URL', DEFAULT_BACKEND_URL)
    file_count, total_bytes, errors = build_crazygames(backend_url=backend_url)
    size_kb = total_bytes / 1024.0
    print(f'[build_crazygames] Built {OUTPUT_DIR} ({file_count} files, {size_kb:.1f} KB)')
    print(f'[build_crazygames] Backend URL: {backend_url}')
    print(f'[build_crazygames] SDK v3 URL:  {CRAZYGAMES_SDK_V3_URL}')
    if errors:
        print('[build_crazygames] VALIDATION FAILED:')
        for err in errors:
            print(f'  - {err}')
        return 1
    print('[build_crazygames] VALIDATION PASSED (0 errors)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
