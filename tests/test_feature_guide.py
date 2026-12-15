"""The feature guide (agent.feature_guide) has to cover everything people can use, and
the places built from it have to match it.

These are the keep-in-sync checks: a new tool, chat command, message tag or message
shortcut without a guide entry fails here, and so does an about-coolton skill whose
generated block wasn't regenerated (`python -m agent.feature_guide --write-skill`).
"""
import importlib
import json
import re
from pathlib import Path

from agent import feature_guide
from agent.feature_guide import FEATURES, INTERNAL_TOOLS

REPO = Path(__file__).resolve().parent.parent
agent_mod = importlib.import_module("agent.agent")


def _covered(attr: str) -> dict[str, str]:
    covered = {}
    for f in FEATURES:
        for name in getattr(f, attr):
            assert name not in covered, f"{name} is in both {covered[name]} and {f.id}"
            covered[name] = f.id
    return covered


def test_every_agent_tool_has_a_guide_entry_or_is_marked_internal():
    tools = set(agent_mod.agent._function_toolset.tools)
    covered = _covered("tools")
    missing = sorted(tools - set(covered) - set(INTERNAL_TOOLS))
    assert not missing, (
        f"tools with no feature guide entry: {missing}. Add them to an entry's `tools` in "
        "agent/feature_guide.py (or to INTERNAL_TOOLS if nobody would ever ask for them)."
    )
    stale = sorted((set(covered) | set(INTERNAL_TOOLS)) - tools)
    assert not stale, f"the guide names tools that don't exist any more: {stale}"
    assert not set(covered) & set(INTERNAL_TOOLS)


def _source_commands() -> set[str]:
    """Every `!command` coolton's code quotes, plus its command tuples and !help."""
    from agent import thread_pins
    from listeners import commands

    found = set(commands.COMMANDS) | set(thread_pins.COMMANDS)
    found |= set(re.findall(r"`(![a-z][a-z-]*)", commands.help_text()))
    for path in [*(REPO / "listeners").rglob("*.py"), *(REPO / "agent").rglob("*.py")]:
        if path.name.startswith("private_hooks") or path.name == "feature_guide.py":
            continue
        text = path.read_text()
        found |= set(re.findall(r"""[`"'](![a-z][a-z-]+)\b""", text))
        for group in re.findall(r"\^!\(([a-z|]+)\)", text):
            found |= {f"!{name}" for name in group.split("|")}
    return found - {"!duration"}  # an argument of !ban, not a command


def _source_message_tags() -> set[str]:
    found = set()
    for path in [*(REPO / "listeners").rglob("*.py"), *(REPO / "agent").rglob("*.py")]:
        if path.name.startswith("private_hooks") or path.name == "feature_guide.py":
            continue
        found |= {f"[!{tag}" for tag in re.findall(r"\[!\\?([A-Z]+)", path.read_text())}
    return found


def test_every_chat_command_and_message_tag_has_a_guide_entry():
    commands = _source_commands()
    tags = _source_message_tags()
    assert {"!help", "!stop", "!btw", "!fork", "!kick-coolton"} <= commands  # the scan finds them
    assert {"[!FAST", "[!WITH"} <= tags
    covered = _covered("commands")
    missing = sorted((commands | tags) - set(covered))
    assert not missing, f"commands or message tags with no feature guide entry: {missing}"
    stale = sorted(set(covered) - commands - tags)
    assert not stale, f"the guide names commands coolton doesn't have: {stale}"


def test_every_message_shortcut_in_the_manifest_has_a_guide_entry():
    manifest = json.loads((REPO / "manifest.json").read_text())
    callbacks = {s["callback_id"] for s in manifest["features"].get("shortcuts", [])}
    assert callbacks  # the manifest has some
    covered = _covered("shortcuts")
    assert sorted(callbacks - set(covered)) == []
    assert sorted(set(covered) - callbacks) == []


def test_the_about_coolton_skill_has_the_generated_feature_list_and_every_title():
    skill = feature_guide.SKILL_PATH.read_text()
    assert feature_guide.skill_with_block(skill) == skill, (
        "skills/about-coolton/SKILL.md is out of date: run `python -m agent.feature_guide --write-skill`"
    )
    missing = [f.title for f in FEATURES if f.title not in skill]
    assert missing == []


def test_skill_with_block_replaces_only_the_generated_block():
    old = f"intro\n\n{feature_guide.SKILL_START}\nstale list\n{feature_guide.SKILL_END}\n\n## rules\nkeep me\n"
    updated = feature_guide.skill_with_block(old)
    assert "stale list" not in updated
    assert updated.startswith("intro\n\n") and updated.endswith("## rules\nkeep me\n")
    assert updated.count(feature_guide.SKILL_START) == 1
    # A skill without the block gets it at the end.
    assert feature_guide.skill_with_block("just text").endswith(feature_guide.SKILL_END + "\n")


def test_each_canvas_section_can_be_found_by_its_header_alone():
    """The canvas sync looks each section up by header text, so a title appearing inside
    another title (or twice) would link to the wrong section."""
    ids = [f.id for f in FEATURES]
    assert len(ids) == len(set(ids))
    titles = [f.title.lower() for f in FEATURES]
    clashes = [(a, b) for a in titles for b in titles if a != b and a in b]
    assert clashes == []
    canvas = feature_guide.render_canvas()
    for f in FEATURES:
        assert canvas.count(f"\n## {f.title}\n") == 1
        assert f.category in feature_guide.CATEGORIES
        assert not re.search(r"[*`_\[]", f.title.replace("[!WITH:tag]", "").replace("[!FAST]", "")
                             .replace("[!DEBUG]", "")), f"{f.id}'s title has Markdown in it"


def test_tips_are_short_and_never_advertise_admin_features():
    tips = feature_guide.tip_features()
    assert all(not f.admin_only for f in tips)
    assert feature_guide.BY_ID["admin-tools"] not in tips
    for f in tips:
        assert len(f.tip) <= 160, f.id
        assert "—" not in f.tip + f.summary + f.body, f"{f.id} has an em dash"


def test_the_canvas_hash_follows_the_content():
    assert feature_guide.canvas_hash("a") == feature_guide.canvas_hash("a")
    assert feature_guide.canvas_hash("a") != feature_guide.canvas_hash("b")
    assert feature_guide.canvas_hash() == feature_guide.canvas_hash(feature_guide.render_canvas())
