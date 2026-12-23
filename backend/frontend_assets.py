"""Version local UI assets without templating or browser-side decisions."""
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import re


def version_index(html: str, static_dir: Path) -> str:
    def version(match):
        name = match.group(1)
        digest = sha256((static_dir / name).read_bytes()).hexdigest()
        return f'/static/{name}?v={digest}'
    return re.sub(r'/static/((?:js|css)/[A-Za-z0-9_.-]+\.(?:js|css))(?=")', version, html)


_CAMERA_SCHEMA_PLACEHOLDER = '<div id="camera-settings-schema" hidden>[]</div>'


def embed_camera_settings_schema(html: str, rows: list) -> str:
    """Embed server-owned JSON as inert, escaped HTML text, not a script."""
    payload = escape(json.dumps(rows))
    return html.replace(_CAMERA_SCHEMA_PLACEHOLDER,
                        '<div id="camera-settings-schema" hidden>' + payload + '</div>', 1)


def rewrite_static_alias(config: str, original: str, demo: str, target: str) -> str:
    """Change only the known /static/ location; fail closed on other layouts."""
    if target not in (original, demo):
        raise ValueError('Unknown static root')
    block_re = re.compile(r'(?m)^([ \t]*location[ \t]+/static/[ \t]*\{[ \t]*\n)([^{}]*)(^[ \t]*\})')
    matches = list(block_re.finditer(config))
    if len(matches) != 1:
        raise ValueError('Expected exactly one /static/ location')
    block = matches[0]
    alias_re = re.compile(r'(?m)^([ \t]*alias[ \t]+)([^;\n]+)(;[ \t]*$)')
    aliases = list(alias_re.finditer(block[2]))
    if len(aliases) != 1 or aliases[0][2] not in (original, demo):
        raise ValueError('Unexpected Nginx static alias')
    body = alias_re.sub(lambda m: m[1] + target + m[3], block[2])
    return config[:block.start()] + block[1] + body + block[3] + config[block.end():]
