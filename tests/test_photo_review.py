import json
from decimal import Decimal

import httpx
import pytest
from django.urls import reverse
from django.utils import timezone

from resale.models import Analysis, Item, OperationKind, PriceSnapshot
from resale.pricing import identity_match
from resale.providers.comparable_web import cited_rows
from resale.tasks import run_operation


pytestmark = pytest.mark.django_db


def hard_drive_proposal():
    return {
        "item_kind": "computer_component",
        "brand": "Western Digital", "model": "WD10EZEX", "variant": "1 TB",
        "manufacturer_part_number": "WD10EZEX", "product_type": "Hard drive",
        "observed_condition": "Light exterior wear", "visible_flaws": ["Scratches on the top cover"],
        "unknown_fields": ["working_status", "Working status not confirmed", "Firmware version 01.01A01"],
        "followup_questions": ["Has the drive been tested?"],
    }


def web_result():
    links = [f"https://www.ebay.com/itm/{123456789000 + index}" for index in range(4)]
    return {
        "output": [
            {"type": "web_search_call", "status": "completed"},
            {"type": "message", "content": [{
                "type": "output_text",
                "text": "\n".join([
                    f"USD 19.99 | Used | Western Digital WD10EZEX 1TB hard drive | {links[0]}?campaign=example",
                    f"USD 27.50 | Used | WD WD10EZEX 1 TB drive | {links[1]}",
                    f"USD 999 | Used | Western Digital WD10EZEX 1TB hard drive | {links[2]}",
                    f"USD 5.00 | For parts | WD10EZEX 1TB for parts | {links[3]}",
                ]),
                "annotations": [{"type": "url_citation", "url": links[index]} for index in (0, 1, 3)],
            }]},
        ],
    }


def test_photo_job_opens_review_and_linked_range_carries_into_confirmation(owner_client, owner, jpeg, settings, monkeypatch):
    settings.OPENAI_API_KEY = "photo-review-test-key"
    monkeypatch.setattr("resale.tasks.identify", lambda *args, **kwargs: (hard_drive_proposal(), []))

    def web_request(method, url, **kwargs):
        assert method == "POST" and url == "https://api.openai.com/v1/responses"
        payload = kwargs["json"]
        assert payload["model"] == "gpt-4.1-mini" and payload["tools"] == [{"type": "web_search"}]
        assert "ebay.com" in payload["instructions"]
        assert "WD10EZEX" in payload["input"]
        assert "owner" not in payload["input"]
        return web_result()

    monkeypatch.setattr("resale.providers.comparable_web.request", web_request)
    owner_client.post(reverse("new_item"), {"photos": jpeg()})
    item = Item.objects.get()
    response = owner_client.post(reverse("analyze", args=[item.pk]), follow=True)
    assert b"Check progress" in response.content and b"Photo analysis queued." not in response.content
    assert b'every 3s' in response.content
    analysis_job = item.operations.get(kind=OperationKind.ANALYZE)
    run_operation.apply(args=[str(analysis_job.pk)], throw=True)
    photo_job = reverse("job", args=[analysis_job.pk])
    details = reverse("detail", args=[item.pk])
    assert owner_client.get(photo_job, HTTP_HX_REQUEST="true")["HX-Redirect"] == details + "#facts"
    assert owner_client.get(photo_job)["Location"] == details + "#facts"

    response = owner_client.get(details)
    initial = response.context["facts_form"].initial
    assert initial["title"] == "Western Digital WD10EZEX 1 TB Hard drive"
    assert "Scratches" in initial["condition_notes"] and "Scratches" in initial["description"]
    assert "hard drive" in initial["tags"]
    assert initial.get("tested", "") == "" and initial["cost"] is None
    assert b"Firmware version, Working status." in response.content
    assert b"Has the drive been tested?" in response.content
    assert b"Searching for comparable listings" in response.content
    assert b"Save USD ask and floor" not in response.content

    price_job = item.operations.get(kind=OperationKind.RESEARCH)
    run_operation.apply(args=[str(price_job.pk)], throw=True)
    snapshot = item.price_snapshots.get()
    assert snapshot.comparables.count() == 3
    assert not snapshot.comparables.filter(included=True).exists()
    assert snapshot.evidence == {}
    assert snapshot.ask == snapshot.floor == Decimal("19.99")
    panel = owner_client.get(reverse("pricing_panel", args=[item.pk]))
    assert b"19.99" in panel.content and b"27.50" in panel.content
    assert b"Preliminary range from 2 listings" in panel.content and b"999" not in panel.content
    assert b"OpenAI Web Search" in panel.content
    assert b"Starting ask and floor are both $19.99" in panel.content

    values = {key: value for key, value in initial.items() if value is not None}
    values.update(confirmed="yes", tested="unknown")
    owner_client.post(reverse("confirm_details", args=[item.pk]), values)
    item.refresh_from_db()
    snapshot.refresh_from_db()
    assert item.approved_at and snapshot.revision == item.revision
    assert item.cost is None and item.facts["tested"] == "unknown"
    assert item.ask == item.floor == Decimal("19.99")
    assert item.price_snapshots.get().comparables.filter(amount=Decimal("19.99")).exists()
    pricing = owner_client.get(details)
    assert pricing.context["price_form"].initial["ask"] == pricing.context["price_form"].initial["floor"] == Decimal("19.99")
    assert b"Save USD ask and floor" in pricing.content


def test_existing_analysis_can_request_prices_without_reanalyzing(owner_client, owner, settings):
    settings.OPENAI_API_KEY = "legacy-review-test-key"
    item = Item.objects.create(owner=owner)
    proposal = hard_drive_proposal()
    del proposal["product_type"]
    Analysis.objects.create(item=item, revision=item.revision, model="gpt-4.1-mini", proposal=proposal)
    response = owner_client.get(reverse("detail", args=[item.pk]))
    assert response.context["facts_form"].initial["title"] == "Western Digital WD10EZEX 1 TB"
    assert b"Find prices" in response.content

    owner_client.post(reverse("research", args=[item.pk]))
    assert item.operations.get().kind == OperationKind.RESEARCH


def test_marketplace_url_requires_citation_and_deduplicates_tracking():
    result = web_result()
    block = result["output"][1]["content"][0]
    block["text"] += "\nUSD 1.99 | Used | Duplicate | https://ebay.com/itm/example/123456789000"
    block["text"] += "\nUSD 1.99 | Used | Search page | https://www.ebay.com/sch/i.html"
    block["annotations"].append({"type": "url_citation", "url": "https://www.ebay.com/sch/i.html"})
    rows = list(cited_rows(result))
    assert len(rows) == 3
    assert rows[0][1] == "https://www.ebay.com/itm/123456789000"


def test_price_matching_distinguishes_storage_capacity_from_throughput():
    facts = {"model": "WD4005FZBX", "variant": "4TB SATA 6Gb/s"}
    assert identity_match("WD4005FZBX 4 TB hard drive", "USD", facts) == ""
    assert "capacity" in identity_match("WD4005FZBX 14TB hard drive", "USD", facts)


def test_confirming_same_identity_while_search_runs_keeps_one_job(owner_client, owner, settings, monkeypatch):
    settings.OPENAI_API_KEY = "review-test-key"
    item = Item.objects.create(owner=owner)
    Analysis.objects.create(item=item, revision=item.revision, model="gpt-4.1-mini", proposal=hard_drive_proposal())
    details = reverse("detail", args=[item.pk])
    initial = owner_client.get(details).context["facts_form"].initial
    values = {key: value for key, value in initial.items() if value is not None}
    values.update(confirmed="yes", tested="untested")
    owner_client.post(reverse("research", args=[item.pk]))
    job = item.operations.get()

    def search(*args, **kwargs):
        owner_client.post(reverse("confirm_details", args=[item.pk]), values)
        return web_result()

    monkeypatch.setattr("resale.providers.comparable_web.request", search)
    run_operation.apply(args=[str(job.pk)], throw=True)

    item.refresh_from_db()
    job.refresh_from_db()
    assert item.approved_at and job.state == "verified"
    assert item.operations.count() == 1
    assert item.price_snapshots.get().revision == item.revision


@pytest.mark.parametrize("accepted", [True, False])
def test_price_search_distinguishes_no_matches_from_provider_rejection(
        accepted, owner_client, owner, settings, monkeypatch):
    settings.OPENAI_API_KEY = "web-search-test-key"
    settings.OPENAI_MODEL = "gpt-4.1-mini"
    item = Item.objects.create(owner=owner)
    Analysis.objects.create(item=item, revision=item.revision, model="gpt-4.1-mini", proposal=hard_drive_proposal())
    owner_client.post(reverse("research", args=[item.pk]))
    job = item.operations.get()

    def upstream(method, url, **kwargs):
        payload = kwargs["json"]
        assert url == "https://api.openai.com/v1/responses"
        assert payload["tools"] == [{"type": "web_search"}]
        if accepted:
            return httpx.Response(200, json={"output": [{"type": "web_search_call", "status": "completed"}]})
        return httpx.Response(400, json={"error": {"param": "tools", "message": "Private upstream details"}})

    monkeypatch.setattr("resale.providers.base.httpx.request", upstream)
    run_operation.apply(args=[str(job.pk)], throw=True)
    job.refresh_from_db()
    notes = json.dumps(item.price_snapshots.get().research_notes)
    assert "Private upstream details" not in notes
    if accepted:
        assert job.state == "verified" and "No usable comparable prices" in notes
    else:
        assert job.state == "failed" and "rejected web search for the configured model" in notes
        assert "No usable comparable prices" not in notes


@pytest.mark.parametrize("prices_saved", [False, True])
def test_single_active_ask_fills_empty_prices_without_using_parts_only_listings(
        prices_saved, owner_client, owner, settings, monkeypatch):
    settings.OPENAI_API_KEY = "initial-prices-test-key"
    item = Item.objects.create(owner=owner, title="WD10EZEX hard drive", approved_at=timezone.now(),
                               facts={"brand": "Western Digital", "model": "WD10EZEX", "variant": "1 TB"})
    expected_ask, expected_floor = Decimal("19.99"), Decimal("19.99")
    if prices_saved:
        expected_ask, expected_floor = Decimal("29.99"), Decimal("23.00")
        item.ask, item.floor = expected_ask, expected_floor
        item.save(update_fields=["ask", "floor"])
        PriceSnapshot.objects.create(item=item, revision=item.revision, ask=item.ask, floor=item.floor, strategy="manual")

    result = web_result()
    block = result["output"][1]["content"][0]
    first, _, _, parts_only = block["text"].splitlines()
    block["text"] = "\n".join([first, parts_only.replace("1TB for parts", "1TB drive")])
    monkeypatch.setattr("resale.providers.comparable_web.request", lambda *args, **kwargs: result)
    owner_client.post(reverse("research", args=[item.pk]))
    run_operation.apply(args=[str(item.operations.get().pk)], throw=True)

    item.refresh_from_db()
    snapshot = item.price_snapshots.get()
    assert (item.ask, item.floor) == (expected_ask, expected_floor)
    assert (snapshot.ask, snapshot.floor) == (expected_ask, expected_floor)
    assert snapshot.strategy == ("manual" if prices_saved else "active_low")
