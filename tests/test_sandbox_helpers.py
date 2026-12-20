from types import SimpleNamespace

import pytest

import agent.sandbox_helpers as helpers_mod


class _FakeCommands:
    def __init__(self, exc=None):
        self.exc = exc

    def run(self, cmd, envs=None, timeout=None):
        if self.exc:
            raise self.exc
        return SimpleNamespace(stdout="", stderr="", exit_code=0)


class _FakeSandbox:
    def __init__(self, sandbox_id="sbx-new", exc=None):
        self.sandbox_id = sandbox_id
        self.commands = _FakeCommands(exc)
        self.killed = False

    def kill(self):
        self.killed = True


class _FakeSandboxAPI:
    def __init__(self, existing=None):
        self.existing = existing or {}
        self.created = []

    def connect(self, sandbox_id, timeout=None):
        if sandbox_id in self.existing:
            return self.existing[sandbox_id]
        return _FakeSandbox(sandbox_id)

    def create(self, template_id=None, timeout=None, lifecycle=None):
        sb = _FakeSandbox(f"sbx-{len(self.created) + 1}")
        sb.timeout, sb.lifecycle = timeout, lifecycle
        self.created.append(sb)
        return sb


_STALE = ("<StreamReset stream_id:1, error_code:2, remote_reset:True>: "
          "The sandbox was killed or reached its end of life while the request was in flight")


@pytest.fixture
def sandbox_env(monkeypatch):
    tokens = []

    def _patch(store_id=None, api=None):
        monkeypatch.setattr(helpers_mod, "Sandbox", api or _FakeSandboxAPI())
        monkeypatch.setattr(helpers_mod, "get_thread_sandbox_id", lambda c, t: store_id)
        monkeypatch.setattr(helpers_mod, "issue_sandbox_token", lambda sid: f"tok-{sid}")
        monkeypatch.setattr(helpers_mod, "save_thread_sandbox_id", lambda c, t, sid: tokens.append(("save", c, t, sid)))
        monkeypatch.setattr(helpers_mod, "delete_thread_sandbox_id", lambda c, t: tokens.append(("del", c, t)))
        monkeypatch.setattr(helpers_mod, "_provision_sandbox", lambda sb, pi=None: "provisioned")
        return tokens

    return _patch


# ---------------------------------------------------------------------------
# _is_stale_sandbox_error
# ---------------------------------------------------------------------------


def test_stale_error_matches_streamreset():
    assert helpers_mod._is_stale_sandbox_error(Exception(_STALE))


def test_stale_error_matches_other_markers():
    assert helpers_mod._is_stale_sandbox_error(Exception("Sandbox is not running"))
    assert helpers_mod._is_stale_sandbox_error(Exception("Paused sandbox sbx-1 not found"))
    from e2b.exceptions import SandboxNotFoundException

    assert helpers_mod._is_stale_sandbox_error(SandboxNotFoundException("not found"))


def test_stale_error_does_not_match_ordinary_errors():
    assert not helpers_mod._is_stale_sandbox_error(Exception("command failed: no space left on device"))
    assert not helpers_mod._is_stale_sandbox_error(Exception("pip install failed"))


# ---------------------------------------------------------------------------
# get_or_create_sandbox
# ---------------------------------------------------------------------------


def test_creates_and_provisions_when_none_stored(sandbox_env):
    api = _FakeSandboxAPI()
    tokens = sandbox_env(store_id=None, api=api)
    sb, proxy = helpers_mod.get_or_create_sandbox("C1", "1.1")
    assert sb is api.created[0]
    assert proxy["token"] == f"tok-{sb.sandbox_id}"
    assert tokens == [("save", "C1", "1.1", sb.sandbox_id)]


def test_reuses_live_stored_sandbox(sandbox_env):
    live = _FakeSandbox("sbx-live")
    api = _FakeSandboxAPI(existing={"sbx-live": live})
    tokens = sandbox_env(store_id="sbx-live", api=api)
    sb, proxy = helpers_mod.get_or_create_sandbox("C1", "1.1")
    assert sb is live
    assert proxy["token"] == "tok-sbx-live"
    assert tokens == []
    assert api.created == []


def test_recreates_when_stored_sandbox_is_dead(sandbox_env):
    dead = _FakeSandbox("sbx-dead", exc=RuntimeError(_STALE))
    api = _FakeSandboxAPI(existing={"sbx-dead": dead})
    tokens = sandbox_env(store_id="sbx-dead", api=api)
    sb, proxy = helpers_mod.get_or_create_sandbox("C1", "1.1")
    assert dead.killed is True
    assert tokens[0] == ("del", "C1", "1.1")
    assert sb is api.created[0]
    assert tokens[-1] == ("save", "C1", "1.1", sb.sandbox_id)


def test_recycling_dead_sandbox_revokes_its_github_proxy_token(sandbox_env, monkeypatch):
    """A sandbox E2B has already recycled must not leave its github_proxy token
    (which the proxy maps straight to the real PAT) valid forever — nothing else
    ever calls revoke_sandbox_token, so this is the only place a dead sandbox's
    token gets cleaned up."""
    revoked = []
    monkeypatch.setattr(helpers_mod, "revoke_sandbox_token", lambda tok: revoked.append(tok))

    dead = _FakeSandbox("sbx-dead-revoke", exc=RuntimeError(_STALE))
    api = _FakeSandboxAPI(existing={"sbx-dead-revoke": dead})
    sandbox_env(store_id="sbx-dead-revoke", api=api)

    helpers_mod.get_or_create_sandbox("C1", "1.1")

    assert revoked == ["tok-sbx-dead-revoke"]
    assert helpers_mod._proxy_cache_get("sbx-dead-revoke") is None


def test_non_stale_error_propagates(sandbox_env):
    bad = _FakeSandbox("sbx-bad", exc=RuntimeError("command failed: no space left on device"))
    api = _FakeSandboxAPI(existing={"sbx-bad": bad})
    sandbox_env(store_id="sbx-bad", api=api)
    with pytest.raises(RuntimeError, match="no space"):
        helpers_mod.get_or_create_sandbox("C1", "1.1")
    assert api.created == []
    assert bad.killed is False


# ---------------------------------------------------------------------------
# kill_thread_sandbox — used when a conversation/thread is deleted outright,
# distinct from _recycle_dead_sandbox's "E2B already killed it" case.
# ---------------------------------------------------------------------------


def test_kill_thread_sandbox_kills_and_cleans_up(sandbox_env, monkeypatch):
    live = _FakeSandbox("sbx-live")
    api = _FakeSandboxAPI(existing={"sbx-live": live})
    tokens = sandbox_env(store_id="sbx-live", api=api)
    revoked = []
    monkeypatch.setattr(helpers_mod, "revoke_sandbox_token", lambda tok: revoked.append(tok))
    helpers_mod._new_proxy_info("sbx-live")

    helpers_mod.kill_thread_sandbox("web", "convo-1")

    assert live.killed is True
    assert tokens == [("del", "web", "convo-1")]
    assert revoked == ["tok-sbx-live"]
    assert helpers_mod._proxy_cache_get("sbx-live") is None


def test_kill_thread_sandbox_is_a_noop_with_nothing_stored(sandbox_env):
    tokens = sandbox_env(store_id=None)
    helpers_mod.kill_thread_sandbox("web", "convo-1")
    assert tokens == []


def test_kill_thread_sandbox_never_raises_if_the_sandbox_is_already_gone(sandbox_env):
    class _ExplodingAPI:
        def connect(self, sandbox_id, timeout=None):
            raise RuntimeError("sandbox not found")

    sandbox_env(store_id="sbx-gone", api=_ExplodingAPI())
    helpers_mod.kill_thread_sandbox("web", "convo-1")  # must not raise


def test_a_new_sandbox_pauses_instead_of_being_killed_when_it_times_out(sandbox_env):
    """E2B's default is 300s and then KILL, which deleted the files of any tool that
    didn't pause the sandbox itself, background jobs, and long commands."""
    api = _FakeSandboxAPI()
    sandbox_env(api=api)
    helpers_mod.get_or_create_sandbox("C1", "1.1")
    (created,) = api.created
    assert created.lifecycle == {"on_timeout": "pause"}
    assert created.timeout == helpers_mod.SANDBOX_TIMEOUT_SECONDS > 300


def test_an_old_proxy_token_is_replaced_before_its_used_again(sandbox_env, monkeypatch):
    """The proxy expires sandbox tokens after a day, so a long-lived sandbox gets a new
    one well before that (and the old one is left to expire, not revoked under a
    background job still using it)."""
    issued = iter(["tok-1", "tok-2"])
    sandbox_env(store_id="sbx-live", api=_FakeSandboxAPI(existing={"sbx-live": _FakeSandbox("sbx-live")}))
    monkeypatch.setattr(helpers_mod, "issue_sandbox_token", lambda sid: next(issued))
    revoked = []
    monkeypatch.setattr(helpers_mod, "revoke_sandbox_token", revoked.append)
    now = helpers_mod.time.time()

    assert helpers_mod.get_or_create_sandbox("C1", "1.1")[1]["token"] == "tok-1"
    assert helpers_mod.get_or_create_sandbox("C1", "1.1")[1]["token"] == "tok-1"  # still fresh
    monkeypatch.setattr(helpers_mod.time, "time", lambda: now + helpers_mod.TOKEN_REFRESH_AFTER_SECONDS + 1)
    assert helpers_mod.get_or_create_sandbox("C1", "1.1")[1]["token"] == "tok-2"
    assert revoked == []
    # Both are still live on the proxy: killing the sandbox revokes both, even after a restart.
    monkeypatch.setattr(helpers_mod, "get_thread_sandbox_id", lambda c, t: "sbx-live")
    helpers_mod.kill_thread_sandbox("C1", "1.1")
    assert revoked == ["tok-1", "tok-2"]


def test_a_sandbox_that_fails_to_get_set_up_is_killed(sandbox_env, monkeypatch):
    """It was never saved, so nothing would ever pause or kill it."""
    api = _FakeSandboxAPI()
    sandbox_env(api=api)

    def no_token(sid):
        raise RuntimeError("proxy admin API is down")

    monkeypatch.setattr(helpers_mod, "issue_sandbox_token", no_token)
    with pytest.raises(RuntimeError, match="admin API"):
        helpers_mod.get_or_create_sandbox("C1", "1.1")
    assert api.created[0].killed is True


def test_per_thread_locks_are_dropped_once_nobody_holds_them():
    before = len(helpers_mod._thread_locks)
    with helpers_mod.sandbox_use("CLOCK", "1.1"):
        assert len(helpers_mod._thread_locks) == before
    with helpers_mod._thread_lock("CLOCK", "1.1"):
        assert len(helpers_mod._thread_locks) == before + 1
    assert len(helpers_mod._thread_locks) == before


def test_attachment_names_stay_in_the_folder_and_never_collide():
    taken = set()
    names = [helpers_mod.attachment_filename(n, taken) for n in
             ("image.png", "image.png", "image.png", "../../.bashrc", "a/b\\c.txt", "", ".hidden", "README")]
    assert names == ["image.png", "image (2).png", "image (3).png", "bashrc", "c.txt", "file", "hidden", "README"]
