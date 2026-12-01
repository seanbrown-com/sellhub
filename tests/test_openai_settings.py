import json
import os

import pytest
from django.test import Client
from django.urls import reverse

from resale.models import Analysis, Item, OpenAIConfig, Operation
from resale.openai_config import api_key_for, configuration_for
from resale.providers.base import ProviderError
from resale.tasks import run_operation


pytestmark = pytest.mark.django_db
FIRST_KEY = "fixture-first-openai-key"
SECOND_KEY = "fixture-second-openai-key"
FINE_TUNED_MODEL = "ft:gpt-4.1-mini-2025-04-14:example:" + "a" * 64 + ":a1b2c3d4"


@pytest.fixture(autouse=True)
def private_secret(settings):
    settings.SECRET_KEY = "test-secret-for-owner-scoped-openai-settings-and-csrf"
    settings.OPENAI_API_KEY = ""


@pytest.fixture(autouse=True)
def models_response(monkeypatch):
    def list_models(method, url, *, headers):
        assert method == "GET" and url == "https://api.openai.com/v1/models"
        assert headers["Authorization"] in {f"Bearer {FIRST_KEY}", f"Bearer {SECOND_KEY}"}
        return {"data": [
            {"id": "vision-model-v2"}, {"id": "vision-model"}, {"id": "vision-model"}, {"id": FINE_TUNED_MODEL},
        ]}

    monkeypatch.setattr("resale.openai_config.request", list_models)


def verify(client, key):
    return client.post(reverse("verify_openai"), {"api_key": key})


def save(client, **overrides):
    data = {
        "api_key": FIRST_KEY, "model": "vision-model", "daily_limit": 3, **overrides,
    }
    if "verification" not in data:
        response = verify(client, data["api_key"])
        assert response.status_code == 200
        data["verification"] = response.json()["verification"]
    return client.post(reverse("save_openai"), data, follow=True)


def test_verification_lists_models_without_storing_key(owner_client, owner, django_user_model):
    response = verify(owner_client, FIRST_KEY)
    assert response.status_code == 200
    data = response.json()
    assert data["models"] == [FINE_TUNED_MODEL, "vision-model", "vision-model-v2"]
    assert FIRST_KEY.encode() not in response.content
    assert "no-store" in response.headers["Cache-Control"]
    assert not OpenAIConfig.objects.filter(owner=owner).exists()

    proof = data["verification"]
    missing = save(owner_client, verification="")
    assert b"Verify your API key before saving." in missing.content
    wrong_key = save(owner_client, api_key=SECOND_KEY, verification=proof)
    assert b"Verify the current API key again before saving." in wrong_key.content
    wrong_model = save(owner_client, model="unlisted-model", verification=proof)
    assert b"Select a model returned" in wrong_model.content
    owner_client.force_login(django_user_model.objects.create_user("different-owner"))
    wrong_owner = save(owner_client, verification=proof)
    assert b"Verify the current API key again before saving." in wrong_owner.content
    assert not OpenAIConfig.objects.exists()


@pytest.mark.parametrize(("provider_status", "http_status", "message"), [
    (401, 400, "OpenAI rejected this API key."),
    (403, 400, "This API key needs permission to list OpenAI models."),
    (429, 502, "OpenAI model verification is unavailable. Try again shortly."),
])
def test_verification_errors_do_not_echo_provider_details(owner_client, monkeypatch, provider_status, http_status, message):
    def fail(*args, **kwargs):
        raise ProviderError(f"Provider response included {FIRST_KEY}", status=provider_status)

    monkeypatch.setattr("resale.openai_config.request", fail)
    response = verify(owner_client, FIRST_KEY)
    assert response.status_code == http_status
    assert response.json() == {"error": message}
    assert not OpenAIConfig.objects.exists()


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
    verify_url = reverse("verify_openai")
    assert verify(Client(), FIRST_KEY).status_code == 302
    assert client.get(verify_url).status_code == 405
    assert verify(client, FIRST_KEY).status_code == 403
    assert not OpenAIConfig.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_settings_unlock_and_load_models_in_browser(live_server, owner, settings, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    settings.OPENAI_MODEL = "vision-model"

    def models(method, url, *, headers):
        if headers["Authorization"] != f"Bearer {FIRST_KEY}":
            raise ProviderError("Invalid key", status=401)
        return {"data": [{"id": "vision-model"}, {"id": FINE_TUNED_MODEL}]}

    monkeypatch.setattr("resale.openai_config.request", models)
    with playwright.sync_playwright() as tools:
        engine = getattr(tools, os.getenv("SELLHUB_BROWSER", "chromium"))
        browser = engine.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
        page = browser.new_page()
        page.goto(live_server.url + reverse("login"))
        page.get_by_label("Username").fill(owner.username)
        page.get_by_label("Password").fill("test-only-book-rose")
        page.get_by_role("button", name="Sign in").click()
        page.get_by_role("link", name="Settings", exact=True).click()

        key = page.get_by_label("API key:", exact=True)
        verify_button = page.get_by_role("button", name="Verify key")
        model = page.get_by_label("Model ID:", exact=True)
        limit = page.get_by_label("Analyses per 24 hours:", exact=True)
        save_button = page.get_by_role("button", name="Save OpenAI settings")
        status = page.locator("[data-verification-status]")
        for control in (verify_button, model, limit, save_button):
            playwright.expect(control).to_be_disabled()

        key.fill(SECOND_KEY)
        verify_button.click()
        playwright.expect(status).to_have_text("OpenAI rejected this API key.")
        playwright.expect(save_button).to_be_disabled()

        key.fill(FIRST_KEY)
        verify_button.click()
        playwright.expect(model).to_have_value("vision-model")
        for control in (model, limit, save_button):
            playwright.expect(control).to_be_enabled()
        model.select_option(FINE_TUNED_MODEL)

        key.fill(SECOND_KEY)
        for control in (model, limit, save_button):
            playwright.expect(control).to_be_disabled()
        key.fill(FIRST_KEY)
        verify_button.click()
        model.select_option(FINE_TUNED_MODEL)
        limit.fill("4")
        save_button.click()
        playwright.expect(page.get_by_text("OpenAI settings saved.", exact=True)).to_be_visible()

        playwright.expect(key).to_have_value("")
        playwright.expect(model).to_be_disabled()
        verify_button.click()
        playwright.expect(model).to_be_enabled()
        playwright.expect(model).to_have_value(FINE_TUNED_MODEL)
        playwright.expect(limit).to_have_value("4")
        browser.close()

    stored = OpenAIConfig.objects.get(owner=owner)
    assert stored.model == FINE_TUNED_MODEL and stored.daily_limit == 4 and api_key_for(stored) == FIRST_KEY
