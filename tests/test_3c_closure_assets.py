import ast
import re
from pathlib import Path
from backend.frontend_assets import version_index

ROOT = Path(__file__).resolve().parents[1]

def test_asset_version_changes_with_content(tmp_path):
    (tmp_path / 'js').mkdir()
    asset = tmp_path / 'js' / 'a.js'
    html = '<script src="/static/js/a.js"></script>'
    asset.write_text('first')
    first = version_index(html, tmp_path)
    asset.write_text('second')
    assert first != version_index(html, tmp_path)
    assert '?v=' in first

def test_every_preloaded_audio_file_is_real_and_phase_specific():
    source = (ROOT / 'flask_app/static/js/solartrigger.js').read_text()
    names = ast.literal_eval(re.search(r'const SOUND_FILES = (\[.*?\]);', source, re.S)[1])
    assert set(names) == {str(p.relative_to(ROOT / 'Sounds')) for p in (ROOT / 'Sounds').rglob('*.wav')}
    assert 'human_wav/totality_minus_10s.wav' in names
    assert '10seconds.wav' not in names


def test_all_index_assets_versioned_from_current_content():
    from hashlib import sha256
    assets = ROOT / 'flask_app/static'
    index = (ROOT / 'flask_app/templates/index.html').read_text()
    result = version_index(index, assets)
    for name in ('js/solartrigger.js', 'css/solartrigger.css', 'js/gps_smartphone.js', 'js/socket.io.min.js'):
        assert f'/static/{name}?v={sha256((assets / name).read_bytes()).hexdigest()}' in result


def test_nginx_alias_switches_both_ways_without_touching_other_locations():
    from backend.frontend_assets import rewrite_static_alias
    old, new = '/old/static/', '/demo/flask_app/static/'
    config = ('server {\n    location /static/ {\n        alias ' + old + ';\n'
              '        expires 1h;\n    }\n    location /else/ {\n        alias ' + old + ';\n    }\n}\n')
    changed = rewrite_static_alias(config, old, new, new)
    assert changed.count('alias ' + new + ';') == 1
    assert changed.count('alias ' + old + ';') == 1
    assert rewrite_static_alias(changed, old, new, old) == config
    assert rewrite_static_alias(changed, old, new, new) == changed


def test_nginx_unknown_static_alias_is_not_modified():
    import pytest
    from backend.frontend_assets import rewrite_static_alias
    with pytest.raises(ValueError, match='Unexpected Nginx static alias'):
        rewrite_static_alias('location /static/ {\n alias /other/;\n}\n', '/old/', '/new/', '/new/')
