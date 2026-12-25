"""code_channel_create_view_tool: a Block Kit tab can be built from a sandbox file under
either name. block_kit_validate_tool takes `blocks_file` and this tool only took
`content_file`, so a call that validated a file and then passed the same file to the tab
died on an unexpected argument (seen live while demoing code channels) and had to be
retried with the other name."""

import contextlib
from unittest.mock import Mock

import pytest

from agent.tool_groups import code_channels


def make_ctx() -> Mock:
    deps = Mock()
    deps.channel_id = "C1"
    deps.thread_ts = ""
    ctx = Mock()
    ctx.deps = deps
    return ctx


@pytest.fixture
def set_view_calls(monkeypatch):
    """A sandbox whose files are known, and a set_view that records what reached it."""
    files = {"blocks.json": '[{"type": "divider"}]', "page.html": "<p>hi</p>"}
    from e2b import FileType
    sandbox = Mock()
    sandbox.files.read = lambda path, format="text": (
        iter([files[path].encode()]) if format == "stream" else files[path].encode() if format == "bytes" else files[path])
    sandbox.files.get_info = lambda path: Mock(type=FileType.FILE, symlink_target=None, size=len(files[path]))

    @contextlib.contextmanager
    def sandbox_use(channel_id, thread_ts):
        yield Mock(sandbox=sandbox)

    monkeypatch.setattr(code_channels, "sandbox_use", sandbox_use)
    monkeypatch.setattr(code_channels, "get_or_create_sandbox", lambda channel_id, thread_ts: (sandbox, None))

    calls = {}

    def fake_set_view(channel_id, view_type, view_key="", name="", content="", blocks="", markdown="",
                      pr_url="", base_branch="", head_branch="", access_level="comment",
                      resource_domains=""):
        calls.update(view_type=view_type, view_key=view_key, blocks=blocks, content=content, markdown=markdown)
        return "Tab added"

    monkeypatch.setattr("agent.tools.code_channel_tools.set_view", fake_set_view)
    return calls


def test_a_block_kit_tab_takes_blocks_file(set_view_calls):
    result = code_channels.code_channel_create_view_tool(
        make_ctx(), "block_kit", view_key="controls", name="interactive", blocks_file="blocks.json",
    )

    assert result == "Tab added"
    assert set_view_calls["blocks"] == '[{"type": "divider"}]'
    assert set_view_calls["view_key"] == "controls"


def test_blocks_file_is_refused_for_a_type_that_does_not_take_blocks(set_view_calls):
    result = code_channels.code_channel_create_view_tool(
        make_ctx(), "html", view_key="demo.html", blocks_file="page.html",
    )

    assert result.startswith("Error: blocks_file is only for block_kit tabs")
    assert set_view_calls == {}


def test_content_file_still_fills_content_for_html(set_view_calls):
    result = code_channels.code_channel_create_view_tool(
        make_ctx(), "html", view_key="demo.html", content_file="page.html",
    )

    assert result == "Tab added"
    assert set_view_calls["content"] == "<p>hi</p>"
