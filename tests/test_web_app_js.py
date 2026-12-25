"""web/static/app.js, run in node: the real functions are cut out of the file and
driven with small stand-ins for the DOM, the API and WebSocket."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "web/static/app.js").read_text()
VENDOR = ROOT / "web/static/vendor"

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="needs node")


def _fn(name: str) -> str:
    m = re.search(rf"  (?:async )?function {name}\(.*?\n  }}\n", APP, re.S)
    assert m, name
    return m.group(0)


def _const(name: str) -> str:
    m = re.search(rf"  const {name} = .*\n", APP)
    assert m, name
    return m.group(0)


def _node(script: str):
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _render(markdown: str) -> str:
    """The real renderMarkdown, with the vendored marked and emoji map; DOMPurify
    and the <template> are passed through (they don't touch shortcodes)."""
    script = f"""
const markedModule = require({json.dumps(str(VENDOR / 'marked.min.js'))});
const marked = markedModule.parse ? markedModule : markedModule.marked;
let EMOJI_MAP = require({json.dumps(str(VENDOR / 'emoji-map.json'))});
const CUSTOM_EMOJI_URL = (name) => `https://cachet.dunkirk.sh/emojis/${{encodeURIComponent(name)}}/r`;
const DOMPurify = {{ sanitize: (html) => html }};
const document = {{ createElement: () => ({{ innerHTML: '', content: {{ querySelectorAll: () => [] }} }}) }};
{_fn('emojiFor')}{_const('SHORTCODE_IN_TEXT')}{_fn('convertShortcodesHTML')}{_fn('renderMarkdown')}
console.log(JSON.stringify(renderMarkdown({json.dumps(markdown)})));
"""
    return _node(script)


def test_timestamps_and_code_keep_their_colons():
    html = _render("Started at 14:05:33\n\n```\n[14:05:33] build :ok_hand:\n```\n\nrun `a:b:c` now\n")
    prose, code = html.split("<pre>")
    assert "Started at 14:05:33" in prose
    assert "[14:05:33] build :ok_hand:" in code
    assert "<code>a:b:c</code>" in html
    assert "emoji-img" not in html and "&lt;img" not in html


def test_shortcodes_in_prose_still_become_emoji():
    html = _render("nice :thumbsup: and :some-custom-thing: and :100:")
    assert "\U0001F44D" in html
    assert 'src="https://cachet.dunkirk.sh/emojis/some-custom-thing/r"' in html
    assert ":100:" not in html  # a known all-digit emoji still converts
