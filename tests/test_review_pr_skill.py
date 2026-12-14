"""The review-pr skill is plain instructions over existing tools, so what keeps it working
(and keeps its finders from acting on anything) is that the tools and subagent target it
names exist and are what it says they are."""
import importlib
import os
import re

from pydantic_ai_skills import SkillsDirectory

from agent import subagents
from tests.test_subagents import _core_names, _deps, _hidden_names, _mcp_platform

agent_mod = importlib.import_module("agent.agent")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL_DIR = os.path.join(REPO, "skills", "review-pr")


def _skill():
    skills = SkillsDirectory(path=os.path.join(REPO, "skills")).get_skills()
    return next(s for uri, s in skills.items() if os.path.basename(uri) == "review-pr")


def test_skill_loads_with_a_description_that_routes_pr_reviews():
    skill = _skill()
    assert skill.name == "review-pr"
    # The description is all the model sees before loading it, and the loader warns past 1024 chars.
    assert len(skill.description) <= 1024
    assert "USE FOR" in skill.description and "DO NOT USE FOR" in skill.description
    assert "pr-and-notify" in skill.description  # sends coolton's own fixes elsewhere


def test_every_tool_the_skill_calls_exists():
    body = open(os.path.join(SKILL_DIR, "SKILL.md")).read()
    named = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", body)) | set(re.findall(r"\b([a-z]+(?:_[a-z]+)+)\(", body))
    assert {"run_linux_command", "delegate_to_subagents", "delegate_to_subagent", "send_card_tool"} <= named
    assert named <= set(agent_mod.agent._function_toolset.tools)


def test_finders_and_verifier_run_on_a_target_that_cannot_post_or_write():
    body = open(os.path.join(SKILL_DIR, "SKILL.md")).read()
    targets = set(re.findall(r'"target": "(\w+)"', body)) | set(re.findall(r'delegate_to_subagent\("(\w+)"', body))
    assert targets == {"explore"}
    sub = subagents.subagent_deps(_deps(platform=_mcp_platform()))
    core, _ = subagents._build_tools("explore", sub, is_vision=False)
    reachable = _core_names(core) | _hidden_names(sub)
    assert {"run_linux_command", "read_sandbox_file_tool"} <= reachable  # clones and reads the PR
    assert not reachable & {"send_message", "post_message_tool", "send_card_tool", "write_sandbox_file_tool",
                            "slack_send_message", "delegate_to_subagents"}
    assert subagents.MAX_PARALLEL >= 3  # the three finders fit in one call
