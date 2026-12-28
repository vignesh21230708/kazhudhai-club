"""
KAZHUDHAI CLUB — scripts/build_web.py
Builds the production static website bundle for Cloudflare Pages Free at:

    dist/web/

Guarantees:
- Reads WEB_BACKEND_URL from environment (default: https://kazhudhai-club.onrender.com).
- Strictly validates WEB_BACKEND_URL (HTTPS only, no credentials, no path/query/fragment,
  no wildcards, no localhost/127.0.0.1 in production).
- Never modifies frontend/ or dist/crazygames/.
- Cleans ONLY dist/web/ before rebuilding.
- Preserves frontend/index.html, L-2 branded loading screen, PWA manifest,
  service-worker.js, .well-known/assetlinks.json, and Cloudflare Pages _headers.
- Excludes Python files, databases, secrets, env files, test files, and OS junk.
- Injects window.KAZHUDHAI_PLATFORM_CONFIG safely inside <head> BEFORE platform.js
  and all API/Socket.IO clients without overwriting existing platform fields.
- Validates the generated output deterministically.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT_DIR / 'frontend'
OUTPUT_DIR = ROOT_DIR / 'dist' / 'web'

DEFAULT_WEB_BACKEND_URL = 'https://kazhudhai-club.onrender.com'

_FORBIDDEN_FILENAMES = frozenset({
    '.env',
    '.env.example',
    '.env.local',
    '.DS_Store',
    'Thumbs.db',
})

_FORBIDDEN_SUFFIXES = (
    '.py',
    '.pyc',
    '.pyo',
    '.db',
    '.sqlite',
    '.sqlite3',
    '.log',
    '.bak',
)

_FORBIDDEN_DIRS = frozenset({
    '__pycache__',
    '.git',
    'tests',
    'node_modules',
})

_CONFIG_MARKER = '<!-- Static Website Backend Configuration -->'


def validate_backend_url(raw_url: str) -> str:
    """
    Validate and normalize WEB_BACKEND_URL into a strict HTTPS origin.
    Rejects non-HTTPS schemes, credentials, wildcards, unexpected paths/queries/fragments,
    and localhost/loopback addresses.
    """
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError('WEB_BACKEND_URL must be a non-empty HTTPS origin URL.')

    candidate = raw_url.strip()
    if '*' in candidate or any(ch.isspace() for ch in candidate):
        raise ValueError(f'WEB_BACKEND_URL contains disallowed characters: {candidate!r}')

    parsed = urlparse(candidate)
    if parsed.scheme.lower() != 'https':
        raise ValueError(f'WEB_BACKEND_URL must use https:// scheme in production, got: {parsed.scheme!r}')
    if parsed.username is not None or parsed.password is not None:
        raise ValueError('WEB_BACKEND_URL must not contain embedded credentials.')
    if not parsed.hostname:
        raise ValueError('WEB_BACKEND_URL is missing a valid hostname.')
    if parsed.hostname.lower() in ('localhost', '127.0.0.1', '::1', '0.0.0.0'):
        raise ValueError(f'WEB_BACKEND_URL must not point to localhost/loopback in production: {parsed.hostname}')
    if parsed.path not in ('', '/'):
        raise ValueError(f'WEB_BACKEND_URL must not contain a path: {parsed.path!r}')
    if parsed.query:
        raise ValueError('WEB_BACKEND_URL must not contain a query string.')
    if parsed.fragment:
        raise ValueError('WEB_BACKEND_URL must not contain a fragment.')

    # Validate explicit port if provided
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError('WEB_BACKEND_URL contains an invalid port.') from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError('WEB_BACKEND_URL port must be between 1 and 65535.')

    host = parsed.hostname.lower()
    if ':' in host:
        host = f'[{host}]'
    netloc = f'{host}:{port}' if port is not None else host
    return f'https://{netloc}'


def _is_excluded_file(filename: str) -> bool:
    if filename in _FORBIDDEN_FILENAMES or filename.startswith('.env.'):
        return True
    lower = filename.lower()
    if lower.endswith(_FORBIDDEN_SUFFIXES):
        return True
    if lower.startswith('test_') and lower.endswith('.js'):
        return True
    return False


def _transform_index_html(html: str, backend_url: str) -> str:
    """Safely inject window.KAZHUDHAI_PLATFORM_CONFIG.backendUrl inside <head>."""
    if '</head>' not in html:
        raise ValueError('frontend/index.html is missing closing </head> tag')
    if _CONFIG_MARKER in html:
        return html

    encoded_url = json.dumps(backend_url)
    injection = (
        f'  {_CONFIG_MARKER}\n'
        '  <script>\n'
        '    window.KAZHUDHAI_PLATFORM_CONFIG = Object.assign(\n'
        '      {},\n'
        '      window.KAZHUDHAI_PLATFORM_CONFIG || {},\n'
        f'      {{ backendUrl: {encoded_url} }}\n'
        '    );\n'
        '  </script>\n'
    )
    return html.replace('</head>', injection + '</head>', 1)


def _copy_frontend_assets(src_dir: Path, dst_dir: Path, backend_url: str) -> list[Path]:
    """Deterministically copy allowed frontend files into dist/web/."""
    copied: list[Path] = []
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = sorted(d for d in dirs if d not in _FORBIDDEN_DIRS)
        rel_root = Path(root).relative_to(src_dir)
        target_root = dst_dir / rel_root
        target_root.mkdir(parents=True, exist_ok=True)

        for fname in sorted(files):
            if _is_excluded_file(fname):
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


def validate_web_bundle(bundle_dir: Path, backend_url: str) -> list[str]:
    """Validate generated dist/web/ bundle and return list of errors (empty = PASS)."""
    errors: list[str] = []
    if not bundle_dir.exists():
        return [f'Web bundle directory missing: {bundle_dir}']

    required_files = (
        'index.html',
        'privacy.html',
        '_headers',
        'manifest.json',
        'service-worker.js',
        '.well-known/assetlinks.json',
        'css/main.css',
        'js/utils/platform.js',
        'js/game/offline-client.js',
        'js/game/online-client.js',
        'js/game/voice-client.js',
        'js/ui/menu.js',
        'js/ui/table.js',
        'js/main.js',
        'js/lib/socket.io.min.js',
        'assets/images/icon-192.svg',
        'assets/images/icon-192.png',
        'assets/images/icon-512.png',
        'assets/images/icon-192-maskable.png',
        'assets/images/icon-512-maskable.png',
        'assets/images/apple-touch-icon.png',
    )
    for rel in required_files:
        if not (bundle_dir / rel).is_file():
            errors.append(f'Missing required web bundle file: {rel}')

    # Ensure zero backend Python, DB, env, or test artifacts leaked in
    for p in bundle_dir.rglob('*'):
        if not p.is_file():
            continue
        if _is_excluded_file(p.name):
            errors.append(f'Forbidden file present in dist/web: {p.relative_to(bundle_dir)}')

    index_path = bundle_dir / 'index.html'
    if index_path.is_file():
        html = index_path.read_text(encoding='utf-8')
        encoded_url = json.dumps(backend_url)
        if html.count(_CONFIG_MARKER) != 1:
            errors.append('Expected exactly 1 static backend config block in dist/web/index.html')
        if f'backendUrl: {encoded_url}' not in html:
            errors.append(f'dist/web/index.html missing expected backendUrl: {backend_url}')
        cfg_idx = html.find(_CONFIG_MARKER)
        plat_idx = html.find('js/utils/platform.js')
        if cfg_idx == -1 or plat_idx == -1 or cfg_idx >= plat_idx:
            errors.append('Static backend config must load strictly BEFORE js/utils/platform.js')
        if 'id="app-loading-screen"' not in html or 'viewBox="0 0 192 192"' not in html:
            errors.append('L-2 branded loading screen missing in dist/web/index.html')
        if 'crazygames-sdk-v3.js' in html or "platform: 'crazygames'" in html:
            errors.append('CrazyGames configuration must NOT leak into dist/web/index.html')
        if 'js/game/offline-engine.js' in html:
            errors.append('dist/web/index.html must not load CrazyGames-only offline-engine.js script tag')

    assetlinks_path = bundle_dir / '.well-known' / 'assetlinks.json'
    if assetlinks_path.is_file():
        try:
            data = json.loads(assetlinks_path.read_text(encoding='utf-8'))
            if not isinstance(data, list) or not data:
                errors.append('.well-known/assetlinks.json must be a non-empty JSON array')
        except json.JSONDecodeError:
            errors.append('.well-known/assetlinks.json is invalid JSON')

    headers_path = bundle_dir / '_headers'
    if headers_path.is_file():
        headers_text = headers_path.read_text(encoding='utf-8')
        if '/.well-known/assetlinks.json' not in headers_text or 'application/json' not in headers_text:
            errors.append('_headers missing application/json Content-Type for /.well-known/assetlinks.json')
        if 'X-Content-Type-Options: nosniff' not in headers_text:
            errors.append('_headers missing X-Content-Type-Options: nosniff')

    return errors


def build_web(backend_url: str = DEFAULT_WEB_BACKEND_URL, output_dir: Path = OUTPUT_DIR) -> tuple[int, int, list[str]]:
    """Build dist/web/ cleanly from frontend/ (never touches dist/crazygames/)."""
    clean_url = validate_backend_url(backend_url)
    # Defensive guard: never allow targeting dist/crazygames or root/frontend
    resolved_out = output_dir.resolve()
    if resolved_out == FRONTEND_DIR.resolve() or resolved_out == (ROOT_DIR / 'dist' / 'crazygames').resolve():
        raise ValueError(f'Refusing to overwrite protected directory: {resolved_out}')

    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    copied = _copy_frontend_assets(FRONTEND_DIR, output_dir, clean_url)
    total_bytes = sum(p.stat().st_size for p in copied if p.is_file())
    errors = validate_web_bundle(output_dir, clean_url)
    return len(copied), total_bytes, errors


def main() -> int:
    raw_backend_url = os.environ.get('WEB_BACKEND_URL', DEFAULT_WEB_BACKEND_URL)
    try:
        clean_url = validate_backend_url(raw_backend_url)
        file_count, total_bytes, errors = build_web(backend_url=clean_url)
    except ValueError as exc:
        print(f'[build_web] CONFIGURATION ERROR: {exc}')
        return 1

    size_kb = total_bytes / 1024.0
    print(f'[build_web] Built {OUTPUT_DIR} ({file_count} files, {size_kb:.1f} KB)')
    print(f'[build_web] Backend URL: {clean_url}')
    if errors:
        print('[build_web] VALIDATION FAILED:')
        for err in errors:
            print(f'  - {err}')
        return 1
    print('[build_web] VALIDATION PASSED (0 errors)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
