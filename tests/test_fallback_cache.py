from types import SimpleNamespace

import pytest

from agent import fallback_cache as fc


@pytest.fixture
def clock(monkeypatch, tmp_path):
    """Replace fallback_cache.time with a controllable clock + tmp store file."""
    now = [1000.0]
    monkeypatch.setattr(fc, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(fc, "FALLBACK_CACHE_FILE", str(tmp_path / "fallback_cache.json"))

    def advance(seconds: float):
        now[0] += seconds

    return advance


def test_set_and_get_working_provider(clock):
    fc.set_working_provider("anthropic")
    assert fc.get_working_provider() == "anthropic"


def test_working_provider_ttl_expires(clock):
    fc.set_working_provider("anthropic")
    clock(fc.WORKING_TTL_SECONDS + 1)
    assert fc.get_working_provider() is None


def test_mark_dead_and_reason(clock):
    fc.mark_dead("groq_oss120b", "401 unauthorized")
    assert fc.get_dead_providers() == {"groq_oss120b": "401 unauthorized"}


def test_dead_ttl_expires(clock):
    fc.mark_dead("openai", "rate limited")
    clock(fc.DEAD_TTL_SECONDS + 1)
    assert fc.get_dead_providers() == {}


def test_mark_dead_clears_working_for_same_provider(clock):
    fc.set_working_provider("openai")
    fc.mark_dead("openai", "boom")
    assert fc.get_working_provider() is None


def test_set_working_clears_dead_mark(clock):
    fc.mark_dead("openai", "boom")
    fc.set_working_provider("openai")
    assert fc.get_dead_providers() == {}
    assert fc.get_working_provider() == "openai"


def test_dead_reason_truncated(clock):
    fc.mark_dead("openai", "x" * 500)
    assert len(fc.get_dead_providers()["openai"]) == 300


def test_clear_cache(clock):
    fc.set_working_provider("openai")
    fc.mark_dead("groq_qwen27b", "err")
    fc.clear_cache()
    assert fc.get_working_provider() is None
    assert fc.get_dead_providers() == {}


def test_corrupt_file_treated_as_empty(clock, tmp_path):
    (tmp_path / "fallback_cache.json").write_text("{not json")
    assert fc.get_working_provider() is None
    assert fc.get_dead_providers() == {}


def test_missing_file_treated_as_empty(clock, tmp_path):
    assert fc.get_working_provider() is None


def test_persisted_across_loads(clock, tmp_path):
    fc.set_working_provider("jams")
    fc.mark_dead("cerebras", "hard")
    cache_file = tmp_path / "fallback_cache.json"
    assert cache_file.exists()
    data = __import__("json").loads(cache_file.read_text())
    assert data["working"]["provider"] == "jams"
    assert "cerebras" in data["dead"]


# ---------------------------------------------------------------------------
# refresh_from_results — the background-refresh bulk write
# ---------------------------------------------------------------------------


def test_refresh_sets_working_to_first_ok_in_priority_order(clock):
    fc.refresh_from_results([("anthropic", False), ("openai", True), ("groq", True)])
    assert fc.get_working_provider() == "openai"


def test_refresh_marks_every_failed_provider_dead(clock):
    fc.refresh_from_results([("anthropic", False), ("openai", True), ("groq", False)])
    dead = fc.get_dead_providers()
    assert set(dead) == {"anthropic", "groq"}


def test_refresh_clears_dead_mark_for_provider_that_now_passes(clock):
    fc.mark_dead("openai", "was down")
    fc.refresh_from_results([("openai", True)])
    assert fc.get_dead_providers() == {}
    assert fc.get_working_provider() == "openai"


def test_refresh_keeps_a_rate_limited_provider_in_the_chain(clock):
    """Free OpenRouter models answer 429 "temporarily rate-limited" often. Busy isn't down:
    turns still try it (its old dead mark goes), it just isn't the working one."""
    fc.mark_dead("openrouter_fb_0", "was down")
    fc.refresh_from_results([("openrouter_fb_0", None), ("groq_0", True)])
    assert fc.get_dead_providers() == {} and fc.get_working_provider() == "groq_0"


@pytest.mark.parametrize("error, kind, rate_limited", [
    ('status_code: 402, body: {"error":"Spending limit reached. Need a higher limit? hey@mahadk.com"}', "key", False),
    ("status_code: 402, body: Insufficient credits", "provider", False),
    ("status_code: 429, body: z-ai/glm-5.3:free is temporarily rate-limited upstream", None, True),
    ('status_code: 429, body: Daily spending limit of $3 reached', "key", False),
    ("status_code: 413, body: Request too large on tokens per minute (TPM)", None, False),
])
def test_how_an_error_is_classified(error, kind, rate_limited):
    assert fc.outage_kind(error) == kind and fc.is_rate_limited(error) is rate_limited


def test_refresh_with_all_failures_clears_working(clock):
    fc.set_working_provider("openai")
    fc.refresh_from_results([("openai", False), ("groq", False)])
    assert fc.get_working_provider() is None
    assert set(fc.get_dead_providers()) == {"openai", "groq"}


def test_refresh_does_not_touch_untested_providers(clock):
    """BYOK, or any provider with no key configured, is never in `results` —
    refresh_from_results must not invent a dead-mark for it."""
    fc.mark_dead("mistral", "previously down, not part of this refresh")
    fc.refresh_from_results([("openai", True)])
    assert fc.get_dead_providers() == {"mistral": "previously down, not part of this refresh"}


# ---------------------------------------------------------------------------
# mark_family_dead / get_dead_families — a family-wide outage (e.g. HCAI's
# whole account hitting its daily spending cap), distinct from the per-model
# dead cache above.
# ---------------------------------------------------------------------------


def test_mark_family_dead_and_reason(clock):
    fc.mark_family_dead("hcai", "daily spending limit of $3 reached")
    assert fc.get_dead_families() == {"hcai": "daily spending limit of $3 reached"}


def test_family_dead_ttl_expires(clock):
    fc.mark_family_dead("hcai", "boom")
    clock(fc.DEAD_TTL_SECONDS + 1)
    assert fc.get_dead_families() == {}


def test_family_reason_truncated(clock):
    fc.mark_family_dead("hcai", "x" * 500)
    assert len(fc.get_dead_families()["hcai"]) == 300


def test_mark_family_dead_clears_working_for_a_member_of_that_family(clock):
    fc.set_working_provider("hcai_2")
    fc.mark_family_dead("hcai", "boom")
    assert fc.get_working_provider() is None


def test_mark_family_dead_leaves_working_for_a_different_provider(clock):
    fc.set_working_provider("anthropic")
    fc.mark_family_dead("hcai", "boom")
    assert fc.get_working_provider() == "anthropic"


def test_per_model_dead_and_family_dead_are_independent(clock):
    fc.mark_dead("hcai_0", "one bad model")
    fc.mark_family_dead("hcai", "whole account capped")
    assert fc.get_dead_providers() == {"hcai_0": "one bad model"}
    assert fc.get_dead_families() == {"hcai": "whole account capped"}


def test_clear_cache_also_clears_dead_families(clock):
    fc.mark_family_dead("hcai", "boom")
    fc.clear_cache()
    assert fc.get_dead_families() == {}


def test_refresh_extends_working_ttl_so_it_does_not_go_stale_between_cycles(clock):
    """The whole point: a repeated refresh keeps bumping the timestamp so the
    entry never organically expires as long as the background job keeps
    running roughly every REFRESH_INTERVAL_SECONDS."""
    fc.refresh_from_results([("openai", True)])
    clock(fc.REFRESH_INTERVAL_SECONDS - 60)  # just before the next scheduled cycle
    assert fc.get_working_provider() == "openai"
    fc.refresh_from_results([("openai", True)])  # the next cycle lands in time
    clock(fc.REFRESH_INTERVAL_SECONDS - 60)
    assert fc.get_working_provider() == "openai"


# ---------------------------------------------------------------------------
# mark_alive / family clearing — a model that just worked (forced [!WITH:tag]
# run, provider test, background refresh) must stop being skipped as dead.
# ---------------------------------------------------------------------------


def test_mark_alive_clears_the_provider_and_its_family_but_keeps_working():
    fc.set_working_provider("hcai_0")
    fc.mark_dead("hcai_2", "boom")
    fc.mark_family_dead("hcai", "Daily spending limit reached")
    fc.set_working_provider("groq_0")

    fc.mark_alive("hcai_2")

    assert "hcai_2" not in fc.get_dead_providers()
    assert "hcai" not in fc.get_dead_families()
    assert fc.get_working_provider() == "groq_0"  # a forced run doesn't reorder everyone


def test_mark_alive_leaves_other_providers_dead():
    fc.mark_dead("groq_0", "boom")
    fc.mark_alive("hcai_0")
    assert "groq_0" in fc.get_dead_providers()


def test_refresh_success_clears_a_family_wide_outage():
    fc.mark_family_dead("hcai", "Daily spending limit reached")
    fc.refresh_from_results([("hcai_0", True), ("groq_0", False)], reason="provider test failed")

    assert "hcai" not in fc.get_dead_families()
    assert fc.get_dead_providers() == {"groq_0": "provider test failed"}
    assert fc.get_working_provider() == "hcai_0"
