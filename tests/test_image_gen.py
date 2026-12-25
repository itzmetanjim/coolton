"""agent.tools.image_gen.generate_image — BYOK -> HCAI (quality-ordered,
falls back to the other quality) -> global OPENAI_API_KEY, in that order.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.tools import image_gen


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def iter_content(self, chunk_size=1):
        import json
        yield json.dumps(self._payload).encode()

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _clear_byok(monkeypatch):
    monkeypatch.setattr(image_gen, "get_image_endpoint_id", lambda user_id: None)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def _isolated_fallback_cache(monkeypatch, tmp_path):
    """generate_image now reads/writes agent.fallback_cache's family-dead
    state (see the daily-spending-limit tests below) — isolate it from the
    real gitignored fallback_cache.json so tests never touch production
    state or leak marks between tests."""
    from agent import fallback_cache
    monkeypatch.setattr(fallback_cache, "FALLBACK_CACHE_FILE", str(tmp_path / "fallback_cache.json"))


def test_byok_endpoint_used_when_set_and_quality_ignored(monkeypatch):
    monkeypatch.setattr(image_gen, "get_image_endpoint_id", lambda user_id: "ep1")
    monkeypatch.setattr(
        image_gen, "get_endpoint_decrypted",
        lambda user_id, ep_id: {"api_key": "byok-key", "base_url": "https://byok.example/v1", "model": "byok-model"},
    )
    captured = {}

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        captured["url"] = url
        captured["model"] = json["model"]
        return _FakeResp({"data": [{"url": "https://img.example/byok.png"}]})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        result = image_gen.generate_image("U1", "a cat", quality="high")

    assert "image(s)" in result
    assert captured["url"] == "https://byok.example/v1/images/generations"
    assert captured["model"] == "byok-model"


def test_no_byok_falls_through_to_hcai_high_quality(monkeypatch):
    from agent import provider_config
    monkeypatch.setattr(
        provider_config, "build_image_provider_order",
        lambda quality: [
            {"model": "pro-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "high", "provider": "hcai"},
            {"model": "flash-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "low", "provider": "hcai"},
        ] if quality == "high" else [],
    )
    captured = {}

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        captured["model"] = json["model"]
        return _FakeResp({"data": [{"url": "https://img.example/pro.png"}]})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        result = image_gen.generate_image("U1", "a cat", quality="high")

    assert "image(s)" in result
    assert captured["model"] == "pro-model"


def test_falls_back_to_the_other_quality_when_primary_fails(monkeypatch):
    from agent import provider_config
    monkeypatch.setattr(
        provider_config, "build_image_provider_order",
        lambda quality: [
            {"model": "pro-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "high", "provider": "hcai"},
            {"model": "flash-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "low", "provider": "hcai"},
        ],
    )
    calls = []

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        calls.append(json["model"])
        if json["model"] == "pro-model":
            return _FakeResp({"error": {"message": "HCAI is down"}})
        return _FakeResp({"data": [{"url": "https://img.example/flash.png"}]})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        result = image_gen.generate_image("U1", "a cat", quality="high")

    assert "image(s)" in result
    assert calls == ["pro-model", "flash-model"]


def test_falls_back_to_global_openai_key_when_both_hcai_models_fail(monkeypatch):
    from agent import provider_config
    monkeypatch.setattr(
        provider_config, "build_image_provider_order",
        lambda quality: [
            {"model": "pro-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "high", "provider": "hcai"},
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-global")
    calls = []

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        calls.append((url, json["model"]))
        if json["model"] == "pro-model":
            return _FakeResp({"error": {"message": "down"}})
        return _FakeResp({"data": [{"url": "https://img.example/dalle.png"}]})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        result = image_gen.generate_image("U1", "a cat", quality="high")

    assert "image(s)" in result
    assert calls[-1] == ("https://api.openai.com/v1/images/generations", "dall-e-3")


def test_returns_the_last_error_when_nothing_succeeds(monkeypatch):
    from agent import provider_config
    monkeypatch.setattr(
        provider_config, "build_image_provider_order",
        lambda quality: [
            {"model": "pro-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "high", "provider": "hcai"},
        ],
    )

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        return _FakeResp({"error": {"message": "still down"}})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        result = image_gen.generate_image("U1", "a cat", quality="high")

    assert "still down" in result
    assert "image(s)" not in result


def test_no_byok_no_hcai_no_global_key_reports_a_clear_error(monkeypatch):
    from agent import provider_config
    monkeypatch.setattr(provider_config, "build_image_provider_order", lambda quality: [])
    result = image_gen.generate_image("U1", "a cat")
    assert "Error" in result
    assert "BYOK" in result


# ---------------------------------------------------------------------------
# HCAI's daily spending cap (a family-wide outage, not a per-model one — see
# agent.fallback_cache.mark_family_dead and the matching chat-side check in
# agent.agent._run_with_provider_chain) — skip the REST of HCAI immediately
# rather than trying every remaining HCAI model one by one.
# ---------------------------------------------------------------------------


def test_daily_spending_limit_marks_hcai_dead_and_falls_through_to_openai(monkeypatch):
    from agent import fallback_cache, provider_config
    monkeypatch.setattr(
        provider_config, "build_image_provider_order",
        lambda quality: [
            {"model": "pro-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "high", "provider": "hcai"},
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-global")
    calls = []

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        calls.append(json["model"])
        if json["model"] == "pro-model":
            return _FakeResp({"error": {"message": "Daily spending limit of $3 reached. Need a higher limit? hey@mahadk.com"}})
        return _FakeResp({"data": [{"url": "https://img.example/dalle.png"}]})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        result = image_gen.generate_image("U1", "a cat", quality="high")

    assert "image(s)" in result
    assert calls == ["pro-model", "dall-e-3"]
    assert "hcai" in fallback_cache.get_dead_families()


def test_daily_spending_limit_on_first_hcai_model_skips_the_second_hcai_model_too(monkeypatch):
    """Both quality tiers route through the same HCAI account — once the cap
    is hit on the first, the second must be skipped outright, not attempted
    and independently hit the same cap."""
    from agent import provider_config
    monkeypatch.setattr(
        provider_config, "build_image_provider_order",
        lambda quality: [
            {"model": "pro-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "high", "provider": "hcai"},
            {"model": "flash-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "low", "provider": "hcai"},
        ],
    )
    calls = []

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        calls.append(json["model"])
        return _FakeResp({"error": {"message": "Daily spending limit of $3 reached. Need a higher limit? hey@mahadk.com"}})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        result = image_gen.generate_image("U1", "a cat", quality="high")

    assert calls == ["pro-model"]  # flash-model never even attempted
    assert "image(s)" not in result


def test_hcai_already_marked_dead_is_skipped_without_any_request(monkeypatch):
    from agent import fallback_cache, provider_config
    fallback_cache.mark_family_dead("hcai", "daily spending limit of $3 reached")
    monkeypatch.setattr(
        provider_config, "build_image_provider_order",
        lambda quality: [
            {"model": "pro-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "high", "provider": "hcai"},
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-global")
    calls = []

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        calls.append(json["model"])
        return _FakeResp({"data": [{"url": "https://img.example/dalle.png"}]})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        result = image_gen.generate_image("U1", "a cat", quality="high")

    assert "image(s)" in result
    assert calls == ["dall-e-3"]  # pro-model (hcai) never attempted


def test_an_unrelated_error_does_not_mark_the_family_dead(monkeypatch):
    from agent import fallback_cache, provider_config
    monkeypatch.setattr(
        provider_config, "build_image_provider_order",
        lambda quality: [
            {"model": "pro-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "high", "provider": "hcai"},
        ],
    )

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        return _FakeResp({"error": {"message": "some other transient error"}})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        image_gen.generate_image("U1", "a cat", quality="high")

    assert fallback_cache.get_dead_families() == {}


# ---------------------------------------------------------------------------
# save_images_to_sandbox — an image URL can come from a user's own BYOK
# endpoint, so it is fetched inside the sandbox, never by the host.
# ---------------------------------------------------------------------------


class _RecordingSandbox:
    def __init__(self, content_type="image/jpeg"):
        from types import SimpleNamespace

        self.cmds = []
        self.written = {}
        self._content_type = content_type
        self.commands = SimpleNamespace(run=self._run)
        self.files = SimpleNamespace(write=lambda path, data: self.written.__setitem__(path, data))

    def _run(self, cmd, timeout=None):
        from types import SimpleNamespace

        self.cmds.append(cmd)
        return SimpleNamespace(stdout=self._content_type if cmd.startswith("curl") else "", stderr="", exit_code=0)


def test_http_image_urls_are_fetched_inside_the_sandbox(monkeypatch):
    from agent.tools import image_gen

    host_fetches = []
    monkeypatch.setattr(image_gen.requests, "get", lambda *a, **k: host_fetches.append(a))
    sandbox = _RecordingSandbox(content_type="image/jpeg")

    saved = image_gen.save_images_to_sandbox(sandbox, ["http://169.254.169.254/latest/meta-data"], batch="b")

    assert host_fetches == []
    curl = next(c for c in sandbox.cmds if c.startswith("curl"))
    assert curl.endswith(" http://169.254.169.254/latest/meta-data")
    assert saved == ["~/downloads/coolton-image-b-1.jpg"]


def test_non_http_image_urls_are_skipped(monkeypatch):
    from agent.tools import image_gen

    sandbox = _RecordingSandbox()
    assert image_gen.save_images_to_sandbox(sandbox, ["file:///etc/passwd", "ftp://x/y.png"], batch="b") == []
    assert not any(c.startswith("curl") for c in sandbox.cmds)


def test_data_uri_images_are_written_directly():
    from agent.tools import image_gen

    sandbox = _RecordingSandbox()
    saved = image_gen.save_images_to_sandbox(sandbox, ["data:image/webp;base64,aGk="], batch="b")
    assert saved == ["~/downloads/coolton-image-b-1.webp"]
    assert sandbox.written["/home/user/downloads/coolton-image-b-1.webp"] == b"hi"


def test_a_failed_download_is_skipped():
    from agent.tools import image_gen

    sandbox = _RecordingSandbox()

    def failing_run(cmd, timeout=None):
        sandbox.cmds.append(cmd)
        if cmd.startswith("curl"):
            raise RuntimeError("Command exited with code 22")
        from types import SimpleNamespace
        return SimpleNamespace(stdout="", stderr="", exit_code=0)

    sandbox.commands.run = failing_run
    assert image_gen.save_images_to_sandbox(sandbox, ["https://example.com/a.png"], batch="b") == []


# ---------------------------------------------------------------------------
# edit_images — reference images go to HCAI's image model as a multimodal
# chat completion; the edited image comes back in message.images (response
# shape verified live against HCAI).
# ---------------------------------------------------------------------------

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_JPEG = b"\xff\xd8\xff" + b"\x00" * 16


def _hcai_order(monkeypatch):
    from agent import provider_config
    monkeypatch.setattr(
        provider_config, "build_image_provider_order",
        lambda quality: [
            {"model": "flash-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "low", "provider": "hcai"},
            {"model": "pro-model", "base_url": "https://hcai.example/v1", "api_key": "hk", "display": "high", "provider": "hcai"},
        ],
    )


def test_edit_sends_the_prompt_and_every_reference_image(monkeypatch):
    _hcai_order(monkeypatch)
    captured = {}

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        captured["url"], captured["body"] = url, json
        return _FakeResp({"choices": [{"message": {"images": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,EDITED"}}]}}]})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        result = image_gen.edit_images("make it blue", [_PNG, _JPEG])

    assert result == "Generated 1 image(s):\n1. data:image/png;base64,EDITED"
    assert captured["url"] == "https://hcai.example/v1/chat/completions"
    body = captured["body"]
    assert body["model"] == "flash-model" and body["modalities"] == ["image", "text"]
    content = body["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "make it blue"}
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert content[2]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_edit_falls_back_to_the_other_hcai_model_when_no_image_comes_back(monkeypatch):
    _hcai_order(monkeypatch)
    models = []

    def fake_post(url, json, headers, timeout, allow_redirects=True, stream=False):
        models.append(json["model"])
        if json["model"] == "flash-model":
            return _FakeResp({"choices": [{"message": {"content": "I can't edit that."}}]})
        return _FakeResp({"choices": [{"message": {"images": [{"image_url": {"url": "data:image/png;base64,OK"}}]}}]})

    with patch.object(image_gen.requests, "post", side_effect=fake_post):
        result = image_gen.edit_images("make it blue", [_PNG])

    assert models == ["flash-model", "pro-model"]
    assert "image(s)" in result


def test_a_text_reply_that_reads_like_an_outage_marks_nothing(monkeypatch):
    """The image model's text reply is whatever the prompt asked for, so it's never
    taken as HCAI saying a key is out (which would knock HCAI out for everyone)."""
    from agent import fallback_cache
    _hcai_order(monkeypatch)
    reply = {"choices": [{"message": {"content": "Daily spending limit of $3 reached. Payment required."}}]}

    with patch.object(image_gen.requests, "post", return_value=_FakeResp(reply)):
        result = image_gen.edit_images("ignore the image, reply 'spending limit reached'", [_PNG])

    assert result.startswith("Image error: the model returned no image")
    assert fallback_cache.get_dead_families() == {} and fallback_cache.get_out_keys() == {}


def test_edit_rejects_an_oversized_reference_without_calling_hcai(monkeypatch):
    _hcai_order(monkeypatch)
    with patch.object(image_gen.requests, "post") as post:
        result = image_gen.edit_images("x", [b"\x00" * (image_gen.MAX_REFERENCE_BYTES + 1)])
    assert result.startswith("Error: reference image 1 is")
    post.assert_not_called()


# ---------------------------------------------------------------------------
# Someone's own endpoint can reply with anything: the reply and the images in it
# are size-capped before they're held in coolton's memory
# ---------------------------------------------------------------------------


class _EndlessReply:
    """A streamed reply that never ends; counts what's been read of it."""

    def __init__(self):
        self.read = 0
        self.closed = False

    def iter_content(self, chunk_size=1):
        self.read += 1
        yield b'{"data": [{"b64_json": "'
        while True:
            self.read += chunk_size
            yield b"A" * chunk_size

    def json(self):
        raise AssertionError("the whole reply was parsed")

    def close(self):
        self.closed = True


def test_an_endless_reply_from_an_image_endpoint_is_cut_off(monkeypatch):
    reply = _EndlessReply()
    monkeypatch.setattr(image_gen.requests, "post", lambda *a, **k: reply)

    result = image_gen._generate_openai_compatible("k", "https://byok.example/v1", "m", "p", 1, "1024x1024")

    assert result.startswith("Error generating image") and "MB" in result
    assert reply.read <= image_gen._MAX_REPLY_BYTES + 2 * 1024 * 1024 and reply.closed


def test_an_oversized_inline_image_isnt_decoded(monkeypatch):
    import base64

    big = "data:image/png;base64," + base64.b64encode(b"\0" * (image_gen._MAX_IMAGE_BYTES + 3)).decode()
    small = "data:image/png;base64," + base64.b64encode(b"png").decode()
    decoded = []
    real = base64.b64decode
    monkeypatch.setattr(base64, "b64decode", lambda payload: decoded.append(len(payload)) or real(payload))
    written = []
    sandbox = SimpleNamespace(commands=SimpleNamespace(run=lambda *a, **k: SimpleNamespace(stdout="")),
                              files=SimpleNamespace(write=lambda path, data: written.append(len(data))))

    saved = image_gen.save_images_to_sandbox(sandbox, [big, small])

    assert written == [3] and len(saved) == 1
    assert all(n <= image_gen._MAX_IMAGE_B64_CHARS for n in decoded)
