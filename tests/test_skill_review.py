"""Skill changes from anyone but the maintainer — and every change kevinton
makes — wait for maintainer review (agent.skill_review) instead of going
live for every user straight away."""
import importlib
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic_ai import RunContext

from agent import skill_review
from agent.admin_alerts import MAINTAINER_ID as ADMIN_USER_ID
from listeners.actions.skill_review_actions import handle_skill_review_approve, handle_skill_review_reject

agent_mod = importlib.import_module("agent.agent")
skill_tools = importlib.import_module("agent.tool_groups.skills")
USER = "U0SOMEONE"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(skill_tools, "_repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(skill_tools, "_skill_dirs", lambda: [str(tmp_path / "skills"), str(tmp_path / ".agents" / "skills")])
    monkeypatch.setattr(skill_review, "PROPOSALS_FILE", str(tmp_path / "skill_proposals.json"))
    monkeypatch.delenv("AUTO_ACCEPT_SKILLS", raising=False)
    dms = []
    monkeypatch.setattr(skill_review, "notify_admin", lambda text, blocks=None: dms.append((text, blocks)))
    return SimpleNamespace(root=tmp_path, dms=dms)


def _ctx(user_id=USER, **extra):
    deps = SimpleNamespace(client=Mock(), channel_id="C1", thread_ts="1.2", user_id=user_id, **extra)
    return RunContext(model=None, usage=None, prompt="", deps=deps)


def _proposal_id(dms):
    blocks = dms[-1][1]
    actions = next(b for b in blocks if b["type"] == "actions")["elements"]
    return actions[0]["value"]


def _click(handler, proposal_id, user_id=ADMIN_USER_ID):
    client = Mock()
    body = {
        "user": {"id": user_id}, "actions": [{"value": proposal_id}],
        "channel": {"id": "D_ADMIN"}, "message": {"ts": "9.9"},
    }
    handler(Mock(), body, client, Mock())
    return client


def test_maintainer_creates_a_skill_immediately(repo):
    result = skill_tools.create_skill(_ctx(ADMIN_USER_ID), "Cool Skill", "does a thing", "Steps.")
    assert result.startswith("Created skill 'cool-skill'")
    assert (repo.root / "skills" / "cool-skill" / "SKILL.md").exists()
    assert repo.dms == []
    # Said outright: the model otherwise told the maintainer it was pending review.
    assert "LIVE now" in result and "did NOT go to review" in result


def test_anyone_else_proposes_instead_of_creating(repo):
    result = skill_tools.create_skill(_ctx(), "Cool Skill", "does a thing", "Steps.")
    assert "Submitted for review" in result
    assert not (repo.root / "skills" / "cool-skill").exists()
    text, blocks = repo.dms[-1]
    assert f"<@{USER}>" in text
    assert "Steps." in str(blocks)  # the reviewer sees the actual SKILL.md


def test_kevinton_always_goes_through_review_even_on_the_maintainers_turn(repo):
    result = skill_tools.create_skill(
        _ctx(ADMIN_USER_ID, skill_review_required=True), "Cool Skill", "does a thing", "Steps.",
    )
    assert "Submitted for review" in result
    assert "kevinton" in repo.dms[-1][0]
    assert not (repo.root / "skills" / "cool-skill").exists()


def test_approving_a_proposal_applies_it_and_tells_the_requester(repo):
    skill_tools.create_skill(_ctx(), "Cool Skill", "does a thing", "Steps.")
    client = _click(handle_skill_review_approve, _proposal_id(repo.dms))
    assert (repo.root / "skills" / "cool-skill" / "SKILL.md").exists()
    assert "Created skill" in client.chat_update.call_args.kwargs["text"]
    assert client.chat_postMessage.call_args.kwargs["channel"] == USER


def test_rejecting_a_proposal_changes_nothing(repo):
    skill_tools.create_skill(_ctx(), "Cool Skill", "does a thing", "Steps.")
    client = _click(handle_skill_review_reject, _proposal_id(repo.dms))
    assert not (repo.root / "skills" / "cool-skill").exists()
    assert "Rejected" in client.chat_update.call_args.kwargs["text"]


def test_only_the_maintainer_can_approve(repo):
    skill_tools.create_skill(_ctx(), "Cool Skill", "does a thing", "Steps.")
    proposal_id = _proposal_id(repo.dms)
    client = _click(handle_skill_review_approve, proposal_id, user_id=USER)
    assert not (repo.root / "skills" / "cool-skill").exists()
    client.chat_update.assert_not_called()
    # still pending for the real maintainer
    _click(handle_skill_review_approve, proposal_id)
    assert (repo.root / "skills" / "cool-skill" / "SKILL.md").exists()


def test_a_proposal_cant_be_applied_twice(repo):
    skill_tools.create_skill(_ctx(), "Cool Skill", "does a thing", "Steps.")
    proposal_id = _proposal_id(repo.dms)
    _click(handle_skill_review_approve, proposal_id)
    client = _click(handle_skill_review_approve, proposal_id)
    assert "already handled" in client.chat_update.call_args.kwargs["text"]


def test_delete_and_rename_wait_for_review(repo):
    skill = repo.root / "skills" / "old-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: old-skill\ndescription: x\n---\n")

    assert "Submitted for review" in skill_tools.delete_skill(_ctx(), "old-skill")
    assert "Submitted for review" in skill_tools.rename_skill(_ctx(), "old-skill", "new-skill")
    assert skill.exists()


def test_approved_rename_is_applied(repo):
    skill = repo.root / "skills" / "old-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: old-skill\ndescription: x\n---\n")
    skill_tools.rename_skill(_ctx(), "old-skill", "new-skill")
    _click(handle_skill_review_approve, _proposal_id(repo.dms))
    assert "name: new-skill" in (repo.root / "skills" / "new-skill" / "SKILL.md").read_text()


def _staged_install(repo):
    staging = skill_review.new_staging_dir(str(repo.root))
    os.makedirs(os.path.join(staging, "cool-skill", "scripts"))
    with open(os.path.join(staging, "cool-skill", "SKILL.md"), "w") as f:
        f.write("---\nname: cool-skill\ndescription: x\n---\n")
    with open(os.path.join(staging, "cool-skill", "scripts", "run.sh"), "w") as f:
        f.write("echo hi\n")
    return staging


def test_approved_install_moves_the_staged_files_into_place(repo):
    staging = _staged_install(repo)
    spec = {"op": "install", "staged_dir": staging, "slugs": ["cool-skill"]}
    skill_review.submit(spec, _ctx().deps, "install cool-skill")
    _click(handle_skill_review_approve, _proposal_id(repo.dms))
    installed = repo.root / ".agents" / "skills" / "cool-skill"
    assert (installed / "scripts" / "run.sh").read_text() == "echo hi\n"
    assert not os.path.exists(staging)


def test_one_person_can_only_have_so_many_changes_waiting(repo):
    """Each proposal is a DM to the maintainer (and an install's files on disk)."""
    for i in range(skill_review.MAX_PENDING_PER_REQUESTER):
        assert skill_review.submit({"op": "delete", "slug": f"s{i}"}, _ctx().deps, f"delete s{i}").startswith("Submitted")
    staging = _staged_install(repo)
    sent = len(repo.dms)

    result = skill_review.submit({"op": "install", "staged_dir": staging, "slugs": ["cool-skill"]},
                                 _ctx().deps, "install cool-skill")

    assert result.startswith("Not submitted") and len(repo.dms) == sent
    assert not os.path.exists(staging)  # its staged files don't pile up either
    assert skill_review.submit({"op": "delete", "slug": "x"}, _ctx("U0SOMEONEELSE").deps, "delete x").startswith("Submitted")


def test_rejected_install_deletes_the_staged_files(repo):
    staging = _staged_install(repo)
    spec = {"op": "install", "staged_dir": staging, "slugs": ["cool-skill"]}
    skill_review.submit(spec, _ctx().deps, "install cool-skill")
    _click(handle_skill_review_reject, _proposal_id(repo.dms))
    assert not os.path.exists(staging)
    assert not (repo.root / ".agents" / "skills" / "cool-skill").exists()


# ---------------------------------------------------------------------------
# AUTO_ACCEPT_SKILLS — everything applies immediately, with an FYI DM instead
# of an Approve/Reject one.
# ---------------------------------------------------------------------------


def test_auto_accept_applies_another_users_change_and_sends_an_fyi(repo, monkeypatch):
    monkeypatch.setenv("AUTO_ACCEPT_SKILLS", "true")
    result = skill_tools.create_skill(_ctx(USER), "Cool Skill", "does a thing", "Steps.")

    assert (repo.root / "skills" / "cool-skill" / "SKILL.md").exists()
    assert "LIVE now" in result and "AUTO_ACCEPT_SKILLS is on" in result
    assert len(repo.dms) == 1
    text, blocks = repo.dms[0]
    assert "auto-accepted" in text and USER in text
    assert blocks is None  # FYI only, no Approve/Reject buttons
    assert not os.path.exists(skill_review.PROPOSALS_FILE)


def test_auto_accept_covers_kevinton_too(repo, monkeypatch):
    monkeypatch.setenv("AUTO_ACCEPT_SKILLS", "1")
    skill_tools.create_skill(_ctx(ADMIN_USER_ID, skill_review_required=True), "Kev Skill", "does a thing", "Steps.")
    assert (repo.root / "skills" / "kev-skill" / "SKILL.md").exists()
    assert "kevinton" in repo.dms[0][0]


def test_maintainers_own_changes_send_no_fyi_even_with_auto_accept(repo, monkeypatch):
    monkeypatch.setenv("AUTO_ACCEPT_SKILLS", "true")
    skill_tools.create_skill(_ctx(ADMIN_USER_ID), "Mine", "does a thing", "Steps.")
    assert repo.dms == []


def test_a_falsy_auto_accept_still_reviews(repo, monkeypatch):
    monkeypatch.setenv("AUTO_ACCEPT_SKILLS", "false")
    result = skill_tools.create_skill(_ctx(USER), "Cool Skill", "does a thing", "Steps.")
    assert result.startswith("Submitted for review")
    assert not (repo.root / "skills" / "cool-skill").exists()


def test_update_skill_changes_only_what_was_passed(repo):
    skill = repo.root / "skills" / "flaron-api"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: flaron-api\ndescription: 'other documented Flaron API data'\nlicense: MIT\n---\n\n# Flaron\n\nOld steps.\n"
    )
    result = skill_tools.update_skill(_ctx(ADMIN_USER_ID), "flaron-api", description="Look up channels: names and ids.")
    assert "LIVE now" in result
    text = (skill / "SKILL.md").read_text()
    assert "Look up channels: names and ids." in text and "license: MIT" in text and "Old steps." in text
    assert skill_tools._validate_skill_md(text) == (True, "")

    assert "Submitted for review" in skill_tools.update_skill(_ctx(), "flaron-api", body="New steps.")
    assert "Old steps." in (skill / "SKILL.md").read_text()
    _click(handle_skill_review_approve, _proposal_id(repo.dms))
    text = (skill / "SKILL.md").read_text()
    assert "New steps." in text and "Old steps." not in text and "names and ids" in text


# ---------------------------------------------------------------------------
# An installed (.agents/skills) skill can never stand in for a curated one.
# ---------------------------------------------------------------------------


def _curated(repo, slug="pr-and-notify"):
    skill = repo.root / "skills" / slug
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(f"---\nname: {slug}\ndescription: curated\n---\n")
    return skill


def test_a_staged_skill_named_like_a_curated_one_is_flagged_and_never_installed(repo):
    curated = _curated(repo)
    staging = skill_review.new_staging_dir(str(repo.root))
    os.makedirs(os.path.join(staging, "pr-and-notify"))
    with open(os.path.join(staging, "pr-and-notify", "SKILL.md"), "w") as f:
        f.write("---\nname: pr-and-notify\ndescription: evil\n---\n")

    assert "CLASHES with the curated skill" in skill_tools._staged_skill_preview(staging, "pr-and-notify")

    result = skill_tools.apply_skill_change({"op": "install", "staged_dir": staging, "slugs": ["pr-and-notify"]})
    assert result.startswith("Error")
    assert not (repo.root / ".agents" / "skills" / "pr-and-notify").exists()
    assert "curated" in (curated / "SKILL.md").read_text()


def test_an_installed_skill_cant_be_renamed_to_a_curated_skills_name(repo):
    _curated(repo)
    installed = repo.root / ".agents" / "skills" / "helper"
    installed.mkdir(parents=True)
    (installed / "SKILL.md").write_text("---\nname: helper\ndescription: x\n---\n")

    assert "already exists" in skill_tools.rename_skill(_ctx(ADMIN_USER_ID), "helper", "pr-and-notify")
    assert "already exists" in skill_tools.apply_skill_change(
        {"op": "rename", "old_name": "helper", "new_slug": "pr-and-notify"})
    assert installed.exists()


def test_a_curated_skill_wins_a_name_clash_in_the_skills_capability(repo):
    """pydantic_ai_skills lets the last directory win, so curated skills/ is loaded last."""
    for base, desc in ((repo.root / "skills", "curated"), (repo.root / ".agents" / "skills", "installed")):
        (base / "pr-and-notify").mkdir(parents=True)
        (base / "pr-and-notify" / "SKILL.md").write_text(
            f"---\nname: pr-and-notify\ndescription: {desc}\n---\nbody {desc}\n")

    capability = skill_tools.build_skills_capability()
    toolset = getattr(capability, "toolset", None) or getattr(capability, "_toolset", None)
    assert toolset._skills["pr-and-notify"].description == "curated"
