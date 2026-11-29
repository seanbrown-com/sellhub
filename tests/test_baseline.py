import pytest
from django.urls import reverse

from resale.models import Item


@pytest.mark.django_db
def test_health_and_incomplete_draft(client, django_user_model):
    owner = django_user_model.objects.create_user("seller")
    item = Item.objects.create(owner=owner)
    assert not item.title and item.ask is None
    assert item.sku.startswith("SH-")
    assert client.get(reverse("health")).content == b"ok"
