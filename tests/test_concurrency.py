from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.db import close_old_connections, connection, connections, transaction

from resale.models import Item, Listing, Operation, Sale
from resale.operations import mark_sold


@pytest.mark.django_db(transaction=True)
def test_duplicate_mark_sold_requests_serialize_in_postgresql(owner):
    if connection.vendor != "postgresql":
        pytest.skip("This test exercises PostgreSQL row locks.")
    item = Item.objects.create(owner=owner)
    Listing.objects.create(item=item, channel="offerup", state="unknown", remote_id="1234")
    barrier = Barrier(2, timeout=10)

    def record():
        close_old_connections()
        try:
            barrier.wait()
            with transaction.atomic():
                return mark_sold(Item.objects.select_for_update().get(pk=item.pk)).pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(record), pool.submit(record)]
        assert requests[0].result(timeout=15) == requests[1].result(timeout=15)
    assert Sale.objects.filter(item=item).count() == 1
    assert Operation.objects.filter(item=item, kind="end").count() == 1
