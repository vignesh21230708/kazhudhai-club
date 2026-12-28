"""
KAZHUDHAI CLUB — tests/test_static_web_build.py
Phase L-3: Static Website Build (Cloudflare Pages) & Isolation Tests.

Verifies:
  1. dist/web/ builds cleanly with index.html, logo/assets, L-2 branded loader,
     manifest.json, service-worker.js, .well-known/assetlinks.json, and _headers.
  2. window.KAZHUDHAI_PLATFORM_CONFIG.backendUrl is injected exactly once,
     loads strictly BEFORE js/utils/platform.js, and preserves any existing keys.
  3. validate_backend_url() strictly rejects non-HTTPS, credentials, localhost,
     wildcards, paths, queries, fragments, invalid ports, and empty strings.
  4. Python, DB, env, log, and test artifacts are excluded from dist/web/.
  5. _headers configures application/json for assetlinks.json, nosniff,
     Referrer-Policy, and no long-term immutable caching for HTML/SW.
  6. Cloudflare _headers and web config do NOT leak into dist/crazygames/;
     CrazyGames OfflineEngine remains included exactly once before offline-client.js.
  7. Source frontend/index.html remains unmutated by build_web.py.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT_DIR))

from scripts.build_crazygames import (
    DEFAULT_BACKEND_URL as CG_DEFAULT_BACKEND_URL,
    build_crazygames,
    validate_bundle as validate_cg_bundle,
)
from scripts.build_web import (
    DEFAULT_WEB_BACKEND_URL,
    build_web,
    validate_backend_url,
    validate_web_bundle,
)


class TestStaticWebBuild(unittest.TestCase):

    def test_01_build_web_output_contents_loader_and_config_order(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir) / 'web'
            count, size, errors = build_web(backend_url=DEFAULT_WEB_BACKEND_URL, output_dir=out_dir)
            self.assertEqual(errors, [])
            self.assertGreaterEqual(count, 25)
            self.assertGreater(size, 0)

            html = (out_dir / 'index.html').read_text(encoding='utf-8')
            self.assertIn('id="app-loading-screen"', html)
            self.assertIn('viewBox="0 0 192 192"', html)
            self.assertIn(f'backendUrl: {json.dumps(DEFAULT_WEB_BACKEND_URL)}', html)
            self.assertEqual(html.count('<!-- Static Website Backend Configuration -->'), 1)
            self.assertLess(
                html.find('<!-- Static Website Backend Configuration -->'),
                html.find('js/utils/platform.js'),
            )
            self.assertNotIn('crazygames-sdk-v3.js', html)
            self.assertNotIn("platform: 'crazygames'", html)
            self.assertNotIn('js/game/offline-engine.js', html)

            # Verify Object.assign preserves pre-existing platform config keys when executed in Node
            script_match = re.search(
                r'<!-- Static Website Backend Configuration -->\s*<script>(.*?)</script>',
                html,
                re.DOTALL,
            )
            self.assertIsNotNone(script_match)
            node_check = (
                "const window = { KAZHUDHAI_PLATFORM_CONFIG: { existingKey: 'keep' } };\n"
                + script_match.group(1)
                + "\nif (window.KAZHUDHAI_PLATFORM_CONFIG.existingKey !== 'keep') process.exit(2);"
                + f"\nif (window.KAZHUDHAI_PLATFORM_CONFIG.backendUrl !== {json.dumps(DEFAULT_WEB_BACKEND_URL)}) process.exit(3);"
                + "\nconsole.log('CFG_OK');"
            )
            proc = subprocess.run(['node'], input=node_check, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), 'CFG_OK')

            # Confirm source frontend/index.html was NOT mutated
            src_html = (ROOT_DIR / 'frontend' / 'index.html').read_text(encoding='utf-8')
            self.assertNotIn('<!-- Static Website Backend Configuration -->', src_html)

    def test_02_validate_backend_url_strict_rules(self):
        self.assertEqual(
            validate_backend_url('https://kazhudhai-club.onrender.com/'),
            'https://kazhudhai-club.onrender.com',
        )
        self.assertEqual(
            validate_backend_url('https://api.example.com:8443'),
            'https://api.example.com:8443',
        )

        invalid_urls = [
            '',
            '   ',
            'http://kazhudhai-club.onrender.com',
            'https://user:pass@kazhudhai-club.onrender.com',
            'https://kazhudhai-club.onrender.com/api',
            'https://kazhudhai-club.onrender.com?foo=bar',
            'https://kazhudhai-club.onrender.com#frag',
            'https://localhost:5000',
            'https://127.0.0.1:5000',
            'https://*.onrender.com',
            'ftp://kazhudhai-club.onrender.com',
            'https://bad.example.com:99999',
        ]
        for bad in invalid_urls:
            with self.subTest(url=bad):
                with self.assertRaises(ValueError):
                    validate_backend_url(bad)

    def test_03_pwa_assetlinks_and_headers_preserved_and_no_forbidden_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir) / 'web'
            _, _, errors = build_web(output_dir=out_dir)
            self.assertEqual(errors, [])

            self.assertTrue((out_dir / 'manifest.json').is_file())
            self.assertTrue((out_dir / 'service-worker.js').is_file())
            self.assertTrue((out_dir / '.well-known' / 'assetlinks.json').is_file())
            self.assertTrue((out_dir / '_headers').is_file())

            headers = (out_dir / '_headers').read_text(encoding='utf-8')
            self.assertIn('/.well-known/assetlinks.json', headers)
            self.assertIn('Content-Type: application/json', headers)
            self.assertIn('X-Content-Type-Options: nosniff', headers)
            self.assertIn('Referrer-Policy: strict-origin-when-cross-origin', headers)
            active_headers = '\n'.join(
                line for line in headers.splitlines()
                if line.strip() and not line.strip().startswith('#')
            )
            self.assertNotIn('immutable', active_headers)

            # Verify validator catches leaked backend/DB/env files
            for leak_name in ('app.py', 'kazhudhai.db', '.env', '.env.production'):
                leak_file = out_dir / leak_name
                leak_file.write_text('x', encoding='utf-8')
                leak_errors = validate_web_bundle(out_dir, DEFAULT_WEB_BACKEND_URL)
                self.assertTrue(any(leak_name in e for e in leak_errors), f'Validator missed {leak_name}')
                leak_file.unlink()

    def test_04_crazygames_bundle_excludes_headers_and_keeps_offline_engine(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cg_dir = Path(tmpdir) / 'crazygames'
            _, _, errors = build_crazygames(backend_url=CG_DEFAULT_BACKEND_URL, output_dir=cg_dir)
            self.assertEqual(errors, [])
            self.assertFalse((cg_dir / '_headers').exists())
            self.assertFalse((cg_dir / 'manifest.json').exists())
            self.assertFalse((cg_dir / 'service-worker.js').exists())
            self.assertFalse((cg_dir / '.well-known').exists())

            html = (cg_dir / 'index.html').read_text(encoding='utf-8')
            self.assertNotIn('<!-- Static Website Backend Configuration -->', html)
            self.assertEqual(html.count('js/game/offline-engine.js'), 1)
            self.assertLess(html.find('js/game/offline-engine.js'), html.find('js/game/offline-client.js'))
            self.assertIn('id="app-loading-screen"', html)

            # Confirm validate_cg_bundle rejects leaked _headers
            (cg_dir / '_headers').write_text('/*\n  X-Test: 1\n', encoding='utf-8')
            self.assertTrue(any('_headers' in e for e in validate_cg_bundle(cg_dir, CG_DEFAULT_BACKEND_URL)))


if __name__ == '__main__':
    unittest.main()
