"""SlackSurface.upload_image: an image shows in the thread, uploaded or as an image block."""

from unittest.mock import Mock

import pytest

from agent.surfaces.slack import SlackSurface


@pytest.fixture
def surface(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr("agent.bucky_client.upload_to_bucky", lambda content, name, mime="": f"https://host/{name}")
    client = Mock()
    client.files_upload_v2.return_value = {"ok": True, "file": {"id": "F1"}}
    return SlackSurface(client, "C1", "1.1", "1.2")


def test_an_image_is_uploaded_to_slack_when_slack_shares_it(surface):
    surface.client.files_info.side_effect = [{"file": {"shares": {}}},
                                             {"file": {"shares": {"public": {"C1": [{"ts": "2.2"}]}}}}]
    result = surface.upload_image(b"png", "main.png", title="main view", comment="here it is")
    assert result.startswith("Uploaded main.png")
    upload = surface.client.files_upload_v2.call_args.kwargs
    assert (upload["channel"], upload["thread_ts"], upload["title"]) == ("C1", "1.1", "main view")
    surface.client.chat_postMessage.assert_not_called()


def test_an_upload_slack_doesnt_share_becomes_an_image_block(surface):
    surface.client.files_info.return_value = {"file": {"shares": {}}}
    result = surface.upload_image(b"png", "main.png", comment="here it is")
    surface.client.files_delete.assert_called_once_with(file="F1")  # no late duplicate
    post = surface.client.chat_postMessage.call_args.kwargs
    assert post["thread_ts"] == "1.1"
    image = post["blocks"][-1]
    assert image["type"] == "image" and image["image_url"] == "https://host/main.png"
    assert post["blocks"][0] == {"type": "markdown", "text": "here it is"}
    assert "as an image" in result


def test_a_failed_upload_becomes_an_image_block(surface):
    surface.client.files_upload_v2.side_effect = RuntimeError("missing_scope")
    surface.upload_image(b"png", "shot.jpg")
    (image,) = surface.client.chat_postMessage.call_args.kwargs["blocks"]
    assert image["image_url"] == "https://host/shot.jpg"
