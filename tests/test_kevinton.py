from unittest.mock import Mock, patch

import agent.kevinton as kevinton


def test_kevinton_enabled_defaults_true(monkeypatch):
    monkeypatch.delenv("KEVINTON_ENABLED", raising=False)
    assert kevinton.kevinton_enabled() is True


def test_kevinton_enabled_false_values(monkeypatch):
    for value in ("false", "False", "0", "no", "off", "  FALSE  "):
        monkeypatch.setenv("KEVINTON_ENABLED", value)
        assert kevinton.kevinton_enabled() is False, f"expected disabled for {value!r}"


def test_kevinton_enabled_true_values(monkeypatch):
    for value in ("true", "1", "yes", "anything-else"):
        monkeypatch.setenv("KEVINTON_ENABLED", value)
        assert kevinton.kevinton_enabled() is True, f"expected enabled for {value!r}"


def test_spawn_kevinton_noop_when_disabled(monkeypatch):
    monkeypatch.setenv("KEVINTON_ENABLED", "false")
    with patch("agent.kevinton.threading.Thread") as thread_cls:
        kevinton.spawn_kevinton("hi", [], "C1", "1.1", deps=Mock())
        thread_cls.assert_not_called()


def test_spawn_kevinton_starts_thread_when_enabled(monkeypatch):
    monkeypatch.delenv("KEVINTON_ENABLED", raising=False)
    with patch("agent.kevinton.threading.Thread") as thread_cls:
        instance = thread_cls.return_value
        kevinton.spawn_kevinton("hi", [], "C1", "1.1", deps=Mock())
        thread_cls.assert_called_once()
        instance.start.assert_called_once()


def test_run_kevinton_marks_its_skill_changes_for_review(monkeypatch):
    """kevinton works from untrusted transcripts, so its skill changes always go
    to maintainer review (agent.skill_review) — without touching the finished
    turn's own deps object."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from agent import kevinton

    seen = {}

    def fake_run_sync(**kwargs):
        seen["deps"] = kwargs["deps"]
        return SimpleNamespace(output="no skill needed")

    monkeypatch.setattr(kevinton, "build_kevinton_agent", lambda: (SimpleNamespace(run_sync=fake_run_sync), []))
    monkeypatch.setattr(kevinton, "_kevinton_model", lambda deps: "test-model")
    monkeypatch.setattr(kevinton, "get_thread_sandbox_id", lambda c, t: None)
    deps = SimpleNamespace(user_id="U1", channel_id="C1", client=Mock(), hidden_toolsets=[])

    assert kevinton.run_kevinton("hi", [], "C1", "1.1", deps) == "no skill needed"
    assert seen["deps"].skill_review_required is True
    assert not hasattr(deps, "skill_review_required")


def test_kevinton_runs_skill_scripts_in_the_sandbox_not_on_the_host():
    """kevinton's skills capability must route run_skill_script through the
    sandbox executor — pydantic_ai_skills' default runs scripts as host
    subprocesses with every secret in the environment."""
    from pydantic_ai_skills import CallableSkillScriptExecutor, LocalSkillScriptExecutor, SkillsCapability

    from agent.tool_groups.skills import _run_skill_script_in_sandbox

    _agent, capabilities = kevinton.build_kevinton_agent()
    skills = [c for c in capabilities if isinstance(c, SkillsCapability)]
    assert len(skills) == 1
    directories = skills[0].directories
    assert directories
    for directory in directories:
        executor = directory._script_executor
        assert isinstance(executor, CallableSkillScriptExecutor)
        assert not isinstance(executor, LocalSkillScriptExecutor)
        assert executor._func is _run_skill_script_in_sandbox


def test_kevinton_gets_no_maintenance_tools_admin_rights_or_personal_mcp_tools(monkeypatch):
    """kevinton reads a transcript others shaped and nobody asked for its run: never the
    maintenance tools, none of the requester's admin rights or personal MCP servers."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from agent import skill_review
    from agent.deferred_tools import HiddenToolset
    from agent.deps import AgentDeps
    from agent.tool_groups.maintenance import TOOL_NAMES as MAINTENANCE_TOOLS
    from agent.turn_guard import PersonalToolset, TurnGuard, admin_rights

    agent, _ = kevinton.build_kevinton_agent()
    tools = set(agent._function_toolset.tools)
    assert "create_skill" in tools and not tools & MAINTENANCE_TOOLS

    seen = {}

    def fake_run_sync(**kwargs):
        seen["deps"] = kwargs["deps"]
        return SimpleNamespace(output="no skill needed")

    monkeypatch.setattr(kevinton, "build_kevinton_agent", lambda: (SimpleNamespace(run_sync=fake_run_sync), []))
    monkeypatch.setattr(kevinton, "_kevinton_model", lambda deps: "test-model")
    monkeypatch.setattr(kevinton, "get_thread_sandbox_id", lambda c, t: None)
    monkeypatch.setenv("AUTO_ACCEPT_SKILLS", "")
    personal = HiddenToolset(PersonalToolset(Mock()))
    slack = HiddenToolset(Mock())
    guard = TurnGuard()
    deps = AgentDeps(client=Mock(), user_id="UADMIN1", channel_id="C1", thread_ts="1.1", message_ts="1.1",
                     maintenance=True, turn_guard=guard, hidden_toolsets=[personal, slack])
    assert admin_rights(deps, "UADMIN1")()

    assert kevinton.run_kevinton("hi", [], "C1", "1.1", deps) == "no skill needed"
    used = seen["deps"]
    assert used.maintenance is False and not admin_rights(used, "UADMIN1")()
    assert skill_review.needs_review(used)
    assert used.hidden_toolsets == [slack]
    assert deps.maintenance and deps.turn_guard is guard and deps.hidden_toolsets == [personal, slack]
