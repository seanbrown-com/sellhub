import json

import pytest
from django.test import Client
from django.urls import reverse

from resale.models import Analysis, Item, OpenAIConfig, Operation
from resale.openai_config import api_key_for, configuration_for
from resale.tasks import run_operation


pytestmark = pytest.mark.django_db
FIRST_KEY = "fixture-first-openai-key"
SECOND_KEY = "fixture-second-openai-key"


@pytest.fixture(autouse=True)
def private_secret(settings):
    settings.SECRET_KEY = "test-secret-for-owner-scoped-openai-settings-and-csrf"
    settings.OPENAI_API_KEY = ""


def save(client, **overrides):
    return client.post(reverse("save_openai"), {
        "api_key": FIRST_KEY, "model": "vision-model", "daily_limit": 3, **overrides,
    }, follow=True)


def test_settings_encrypt_keep_and_replace_key(owner_client, owner, django_user_model):
    response = save(owner_client)
    stored = OpenAIConfig.objects.get(owner=owner)
    assert stored.model == "vision-model" and stored.daily_limit == 3
    assert FIRST_KEY not in stored.encrypted_api_key
    assert FIRST_KEY.encode() not in response.content and b"API key saved." in response.content
    assert api_key_for(stored) == FIRST_KEY

    save(owner_client, api_key="", model="vision-model-v2", daily_limit=0)
    stored.refresh_from_db()
    assert stored.model == "vision-model-v2" and api_key_for(stored) == FIRST_KEY
    assert b"Photo analysis is paused." in owner_client.get(reverse("connections")).content

    invalid = save(owner_client, api_key=SECOND_KEY, daily_limit=-1)
    stored.refresh_from_db()
    assert api_key_for(stored) == FIRST_KEY and SECOND_KEY.encode() not in invalid.content
    save(owner_client, api_key=SECOND_KEY)
    stored.refresh_from_db()
    assert api_key_for(stored) == SECOND_KEY and SECOND_KEY not in stored.encrypted_api_key

    other = django_user_model.objects.create_user("other-owner")
    owner_client.force_login(other)
    assert b"API key saved." not in owner_client.get(reverse("connections")).content
    assert not OpenAIConfig.objects.filter(owner=other).exists()


def test_worker_uses_owner_settings_and_enforces_daily_limit(owner_client, owner, jpeg, monkeypatch):
    save(owner_client, daily_limit=1)
    owner_client.post(reverse("new_item"), {"photos": jpeg()})
    item = Item.objects.get()
    assert b"Analyze photos" in owner_client.get(reverse("detail", args=[item.pk])).content

    def mocked_request(method, url, *, headers, json: dict):
        assert method == "POST" and url.startswith("https://api.openai.com/")
        assert headers["Authorization"] == f"Bearer {FIRST_KEY}"
        assert json["model"] == "vision-model"
        assert json["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        return {"choices": [{"message": {"content": '{"item_kind":"other","evidence":[]}'}}]}

    monkeypatch.setattr("resale.recognition.request", mocked_request)
    analyze = reverse("analyze", args=[item.pk])
    assert owner_client.post(analyze).status_code == 302
    op = Operation.objects.get(owner=owner)
    assert FIRST_KEY not in json.dumps(op.payload)
    run_operation.apply(args=[str(op.pk)], throw=True)
    assert Analysis.objects.get().model == "vision-model"

    response = owner_client.post(analyze, follow=True)
    assert b"The 24-hour photo analysis limit has been reached." in response.content
    assert Operation.objects.filter(owner=owner).count() == 1


def test_legacy_key_can_move_to_settings_and_removal_stays_disabled(owner_client, owner, settings, jpeg, monkeypatch):
    settings.OPENAI_API_KEY = FIRST_KEY
    assert b"Using the server key." in owner_client.get(reverse("connections")).content
    response = save(owner_client, api_key="")
    config = OpenAIConfig.objects.get(owner=owner)
    assert config.encrypted_api_key and api_key_for(config) == FIRST_KEY
    assert FIRST_KEY.encode() not in response.content

    owner_client.post(reverse("new_item"), {"photos": jpeg()})
    item = Item.objects.get()
    owner_client.post(reverse("analyze", args=[item.pk]))
    op = Operation.objects.get()
    response = owner_client.post(reverse("save_openai"), {"action": "remove"}, follow=True)
    assert b"OpenAI API key removed." in response.content
    assert b"Add an API key to enable photo analysis." in response.content
    assert configuration_for(owner).encrypted_api_key == ""
    assert b"Using the server key." not in response.content
    monkeypatch.setattr("resale.recognition.request", lambda *args, **kwargs: pytest.fail("Key was removed."))
    run_operation.apply(args=[str(op.pk)], throw=True)
    op.refresh_from_db()
    assert op.state == "failed" and "Add an OpenAI API key" in op.message


def test_only_authenticated_csrf_valid_post_can_change_openai_settings(owner):
    url = reverse("save_openai")
    assert Client().post(url, {"action": "remove"}).status_code == 302
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner)
    assert client.get(url).status_code == 405
    assert client.post(url, {"action": "remove"}).status_code == 403
    assert not OpenAIConfig.objects.exists()
