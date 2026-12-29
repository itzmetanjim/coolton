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


# selectConversation + connectStream with the page's globals stubbed out.
_CONVERSATION_HARNESS = """
let stopStream = null, selectionCount = 0, currentConversationId = null;
let activeTurnEl = null, isWorking = false, isStopping = false, spineNodeByStepId, stepStartTs, messageElBySeq;
const pendingSends = []; const UNTITLED = 'Untitled';
const rendered = [];
const transcriptEl = { set innerHTML(v) { rendered.length = 0; }, appendChild() {}, querySelector() { return null; } };
const statusTitleEl = { textContent: '' };
const emptyStateEl = { cloneNode() { return { removeAttribute() {}, hidden: true }; } };
const history = { pushState() {} };
const location = { pathname: '/', protocol: 'http:', host: 'x' };
const noop = () => {};
const adoptDraftFor = noop, saveDraft = noop, loadDraft = noop, dropPendingSends = noop, updateComposerState = noop,
      updateStatusBar = noop, markSidebarActive = noop, setThinking = noop, scrollToBottom = noop,
      scrollToBottomIfNearBottom = noop;
function handleEvent(ev) { rendered.push(ev.text); }
const resolvers = {};
function apiJson(path) { return new Promise((r) => { (resolvers[path] = resolvers[path] || []).push(r); }); }
function respond(id, data) { resolvers['/api/conversations/' + id].shift()(data); }

const listeners = [];
function addListener(type, fn, opts) {
  const signal = opts && opts.signal;
  if (signal && signal.aborted) return;
  const entry = { type, fn };
  listeners.push(entry);
  if (signal) signal.addEventListener('abort', () => listeners.splice(listeners.indexOf(entry), 1));
}
const document = { hidden: false, addEventListener: addListener };
const window = { addEventListener: addListener };
function fire(type) { listeners.filter((l) => l.type === type).forEach((l) => l.fn()); }
const sockets = [];
class WebSocket {
  constructor(url) { this.url = url; this.readyState = 1; sockets.push(this); }
  close() { if (this.readyState === 3) return; this.readyState = 3; if (this.onclose) this.onclose(); }
}
WebSocket.OPEN = 1;
"""


def _conversation_script(body: str) -> str:
    fns = "".join(_fn(n) for n in ("resetConversationView", "selectConversation", "closeStream", "connectStream"))
    return _CONVERSATION_HARNESS + fns + "(async () => {\n" + body + "\n})();"


def test_coming_back_to_a_conversation_and_showing_the_tab_opens_one_socket():
    """Every connectStream used to leave its visibilitychange listener behind, so
    A -> B -> A and then a tab hide/show reopened a socket per earlier visit to A,
    and every event rendered once per socket."""
    result = _node(_conversation_script("""
  for (const [id, seq] of [['A', 5], ['B', 3], ['A', 9]]) {
    const done = selectConversation(id);
    respond(id, { meta: { title: id }, events: [{ seq, text: id }] });
    await done;
  }
  document.hidden = true; fire('visibilitychange');
  document.hidden = false; fire('visibilitychange');
  console.log(JSON.stringify(sockets.filter((s) => s.readyState === 1).map((s) => s.url)));
"""))
    assert result == ["ws://x/ws/conversations/A?after=9"]


def test_a_conversation_that_loads_after_a_newer_pick_is_not_drawn():
    """Clicking A then B quickly: A's late response used to render its events and
    title into B's view."""
    result = _node(_conversation_script("""
  const a = selectConversation('A');
  const b = selectConversation('B');
  respond('B', { meta: { title: 'Title B' }, events: [{ seq: 1, text: 'B says hi' }] });
  await b;
  respond('A', { meta: { title: 'Title A' }, events: [{ seq: 1, text: 'A secret' }] });
  await a;
  console.log(JSON.stringify({ title: statusTitleEl.textContent, rendered, sockets: sockets.map((s) => s.url) }));
"""))
    assert result == {"title": "Title B", "rendered": ["B says hi"], "sockets": ["ws://x/ws/conversations/B?after=1"]}


def test_picking_the_same_conversation_twice_draws_it_once():
    result = _node(_conversation_script("""
  const first = selectConversation('A');
  const second = selectConversation('A');
  respond('A', { meta: { title: 'A' }, events: [{ seq: 1, text: 'newer load' }] });
  await first;
  respond('A', { meta: { title: 'A' }, events: [{ seq: 1, text: 'older load' }] });
  await second;
  console.log(JSON.stringify(rendered));
"""))
    # Whichever response lands, the view holds one copy, from the newest pick.
    assert result == ["older load"]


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
