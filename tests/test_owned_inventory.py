import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from resale.channels import assisted_listing
from resale.models import Channel, Connection, Operation
from resale.providers.base import ProviderError
from resale.providers.reverb import Reverb
from resale.tasks import run_operation


def test_craigslist_handoff_requires_a_local_host():
    assert assisted_listing(Channel.CRAIGSLIST, "https://seattle.craigslist.org/see/msg/d/cymbal/123456.html?foo=bar") == (
        "123456", "https://seattle.craigslist.org/see/msg/d/cymbal/123456.html",
    )
    with pytest.raises(ValidationError):
        assisted_listing(Channel.CRAIGSLIST, "https://seattle.craigslist.org.example.com/msg/123456.html")


@pytest.mark.django_db
def test_owned_inventory_scope_revocation_and_account_matches(owner, owner_client, django_user_model, monkeypatch):
    connection = Connection.objects.create(owner=owner, channel="reverb", account="39", environment="sandbox",
                                           encrypted_credentials="fixture")
    url = reverse("refresh_owned_inventory", args=[connection.pk])
    assert owner_client.post(url).url == reverse("connections")
    assert Operation.objects.count() == 0
    connection.scopes = "read_listings"
    connection.save(update_fields=["scopes"])
    assert owner_client.post(url).url == owner_client.post(url).url
    op = Operation.objects.get()
    outsider = Client()
    outsider.force_login(django_user_model.objects.create_user("another-owner"))
    assert outsider.post(url).status_code == 404
    assert outsider.get(reverse("job", args=[op.pk])).status_code == 404
    monkeypatch.setattr("resale.owned_inventory.access_token", lambda connection: "test-token")
    calls = []
    rows = [{"id": 31, "shop_id": 39, "title": "Cymbal", "state": "live",
             "price": {"currency": "USD", "amount": "150.00"},
             "_links": {"web": {"href": "https://sandbox.reverb.com/item/31-cymbal"}}}]

    def pages(self, limit):
        calls.append(limit)
        yield rows, False

    monkeypatch.setattr(Reverb, "owned_pages", pages)
    run_operation.apply(args=[str(op.pk)], throw=True)
    op.refresh_from_db()
    assert op.state == "verified" and op.payload["result"]["listings"][0]["price"] == "150.00"
    assert b"Untracked" in owner_client.get(reverse("job", args=[op.pk])).content

    connection.enabled = False
    connection.save(update_fields=["enabled"])
    Operation.objects.filter(pk=op.pk).update(state="queued", next_at=op.created_at)
    run_operation.apply(args=[str(op.pk)], throw=True)
    op.refresh_from_db()
    assert op.state == "failed" and calls == [100]


def test_reverb_pagination_rejects_outside_origins(monkeypatch):
    client = Reverb(Connection(environment="sandbox", account="39"), "fixture")
    monkeypatch.setattr(client, "verify_shop", lambda: None)
    monkeypatch.setattr(client, "api", lambda *a, **kw: {
        "listings": [{}], "_links": {"next": {"href": "https://elsewhere.example/api/my/listings?page=2"}},
    })
    with pytest.raises(ProviderError, match="pagination"):
        list(client.owned_pages(100))
