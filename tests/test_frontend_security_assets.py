import hashlib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_dompurify_vendor_asset_matches_verified_3_5_1_release():
    asset = (ROOT / 'static' / 'vendor' / 'purify.min.js').read_bytes()
    # apply_patch keeps a final LF in tracked text files; the signed release
    # asset omits it, so hash the exact release content after removing that LF.
    release_content = asset[:-1] if asset.endswith(b'\n') else asset

    assert hashlib.sha256(release_content).hexdigest() == (
        'a13be6d8a4a810f42894a3112b219d642e403146100afee22d923a0ae9476d64'
    )
    assert b'DOMPurify 3.5.1' in release_content


def test_layout_cache_key_tracks_dompurify_release():
    layout = (ROOT / 'templates' / 'layout.html').read_text(encoding='utf-8')
    assert "vendor/purify.min.js') }}?v=3.5.1" in layout
