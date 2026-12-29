from agent import signing


def test_a_token_round_trips_and_a_mangled_one_is_refused(monkeypatch):
    monkeypatch.setenv("COOLTON_WEB_SECRET", "s3cret")
    token = signing.sign("p", {"a": 1})

    assert signing.verify("p", token) == {"a": 1}
    assert signing.verify("other", token) is None
    assert signing.verify("p", token[:-2] + "é") is None  # non-ASCII signature: refused, not a crash
