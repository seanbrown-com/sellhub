import asyncio
import json
import os
from datetime import datetime, timedelta, timezone as utc_timezone

import pytest
from django.urls import reverse
from django.utils import timezone

from deploy.craigslist_page import posting_status, seller_fingerprint
from deploy.offerup_page import my_items_status
from deploy.viewer_policy import CRAIGSLIST_ACCOUNT, OFFERUP_HOME, offerup_status_query
from resale.models import (
    BrowserPermissionAttestation, BrowserWorkflowAccount, BrowserWorkflowSession, Channel, Listing, ListingDraft,
    ListingState, Operation, OperationKind, OperationState,
)
from resale.tasks import run_operation, schedule_browser_verifications
from resale.workflow_sessions import purge_expired_browser_data, save_session
from resale.workflow_verification import POST_KEYS
from tests.test_workflow import priced, reviewed


PROFILE = OFFERUP_HOME + "p/12345"
OFFER_ID = "11111111-2222-3333-aaaa-444444444444"
OTHER_ID = "22222222-2222-3333-aaaa-444444444444"
OFFER_URL = OFFERUP_HOME + f"item/detail/{OFFER_ID}"
CL_ID = "8011108122"
CL_URL = "https://www.craigslist.org/view/d/test-post/Zz8Hk8dV1Rx4ea7VmTUxTC"
EMAIL = "seller@example.test"
FINGERPRINT = seller_fingerprint(EMAIL)


def test_offerup_worker_allows_only_named_seller_graphql_reads():
    endpoint = OFFERUP_HOME + "api/graphql"
    operation = {"operationName": "GetMySellingListings",
                 "query": "query GetMySellingListings { fetchMyOfferSellingData { nextPageCursor } }"}
    assert offerup_status_query(endpoint, json.dumps(operation))
    assert not offerup_status_query(endpoint, json.dumps({
        "operationName": "ArchiveListing", "query": "mutation ArchiveListing { archiveItem }",
    }))
    assert not offerup_status_query(endpoint, json.dumps({**operation, "query": "mutation GetMySellingListings { markSold }"}))
    assert not offerup_status_query(endpoint, json.dumps([operation]))
    assert not offerup_status_query(endpoint, '{"query":"mutation GetMySellingListings { markSold }",' +
                                   json.dumps(operation)[1:])
    assert not offerup_status_query("https://elsewhere.example/api/graphql", json.dumps(operation))


@pytest.mark.django_db
def test_pending_offerup_post_recovers_and_uses_saved_read_only_session(owner, owner_client, priced, settings, monkeypatch):
    settings.SECRET_KEY = "verification-fixture-private-key-available-to-the-worker"
    owner_client.force_login(owner)
    settings.OFFERUP_VIEWER_ENABLED = True
    settings.BROWSER_VIEWER_URL = "http://viewer.example.test"
    settings.BROWSER_VIEWER_KEY = "fixture-browser-verification-key-only"
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace=Channel.OFFERUP,
                                                      label="Seller", offerup_profile=PROFILE)
    BrowserPermissionAttestation.objects.create(account=account, action="publish", granted=True, recorded_by=owner)
    storage = {"cookies": [], "origins": []}
    save_session(account, storage, remote_identity=PROFILE, keep_for_status_checks=True)
    BrowserWorkflowSession.objects.filter(account=account).update(expires_at=timezone.now() - timedelta(hours=1))
    purge_expired_browser_data()
    assert BrowserWorkflowSession.objects.filter(account=account).exists()
    draft = ListingDraft.objects.create(item=priced, channel=Channel.OFFERUP, revision=priced.revision,
                                        approved_at=timezone.now(), snapshot={
        "title": "Approved title", "body": "Approved description", "price": "150.00",
    })
    op = Operation.objects.create(
        item=priced, owner=owner, kind=OperationKind.PUBLISH, state=OperationState.PENDING,
        key=f"{POST_KEYS[Channel.OFFERUP]}{draft.pk}", next_at=None,
        write_checkpoint="offerup_browser_post_requested", revision=draft.revision, browser_account=account,
        payload={"profile": PROFILE, "remote_id": OFFER_ID},
    )
    offered = OTHER_ID

    def viewer(key, action, payload):
        assert len(key) == 32 and action == "listingstatus" and payload["storage"] == storage
        assert payload["identity"] == PROFILE
        assert payload["target"]["remote_id"] == OFFER_ID
        return {"remote_id": offered, "url": OFFERUP_HOME + f"item/detail/{offered}", "state": "active"}

    monkeypatch.setattr("resale.workflow_verification.viewer_request", viewer)
    schedule_browser_verifications.run()
    run_operation.run(str(op.pk))
    op.refresh_from_db()
    assert op.state == OperationState.PENDING and not Listing.objects.exists()
    progress = reverse("progress", args=[priced.pk])
    assert b"Verification of OfferUp post in progress" in owner_client.get(progress).content
    offered = OFFER_ID
    Operation.objects.filter(pk=op.pk).update(next_at=timezone.now())
    run_operation.run(str(op.pk))
    run_operation.run(str(op.pk))
    op.refresh_from_db()
    assert op.state == OperationState.VERIFIED
    assert op.listing.state == ListingState.ACTIVE and op.listing.url == OFFER_URL
    assert b"Verification of OfferUp post in progress" not in owner_client.get(progress).content
    assert Listing.objects.filter(draft=draft).count() == 1


@pytest.mark.django_db
def test_periodic_craigslist_verification_requires_explicit_expiry(owner, owner_client, priced, settings, monkeypatch):
    settings.SECRET_KEY = "verification-fixture-private-key-available-to-the-worker"
    owner_client.force_login(owner)
    settings.CRAIGSLIST_VIEWER_ENABLED = True
    settings.BROWSER_VIEWER_URL = "http://viewer.example.test"
    settings.BROWSER_VIEWER_KEY = "fixture-browser-verification-key-only"
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace=Channel.CRAIGSLIST,
                                                      label="Seller", craigslist_identity=FINGERPRINT)
    BrowserPermissionAttestation.objects.create(account=account, action="publish", granted=True, recorded_by=owner)
    save_session(account, {"cookies": [], "origins": []}, remote_identity=FINGERPRINT, keep_for_status_checks=True)
    listing = Listing.objects.create(item=priced, channel=Channel.CRAIGSLIST, remote_id=CL_ID, url=CL_URL,
                                      browser_account=account, state=ListingState.ACTIVE,
                                      last_verified_at=timezone.now() - timedelta(days=31),
                                      observed_state=ListingState.ACTIVE, verification_source="marketplace")
    evidence = {}

    def viewer(key, action, payload):
        assert action == "listingstatus" and payload["target"] == {"remote_id": CL_ID, "url": CL_URL}
        return evidence

    monkeypatch.setattr("resale.workflow_verification.viewer_request", viewer)
    for _ in range(2):
        schedule_browser_verifications.run()
    op = listing.operations.get(kind=OperationKind.SYNC)
    run_operation.run(str(op.pk))
    listing.refresh_from_db()
    assert listing.state == ListingState.ACTIVE and listing.observed_state == ListingState.ACTIVE
    assert listing.last_verified_at < timezone.now() - timedelta(days=30)
    evidence = {"remote_id": CL_ID, "url": CL_URL, "state": "expired"}
    Operation.objects.filter(pk=op.pk).update(next_at=timezone.now())
    run_operation.run(str(op.pk))
    listing.refresh_from_db()
    assert listing.state == ListingState.ENDED and listing.observed_state == "expired"
    assert not priced.sales.exists()
    assert b"Expired" in owner_client.get(reverse("progress", args=[priced.pk])).content
    assert b'aria-label="Active marketplaces"' not in owner_client.get(reverse("dashboard")).content


def test_seller_browser_status_uses_the_exact_visible_item():
    playwright = pytest.importorskip("playwright.async_api")
    now = datetime.now(utc_timezone.utc)
    submitted = (now - timedelta(minutes=2)).isoformat()
    posted = (now - timedelta(minutes=1)).isoformat()

    def cl_row(identifier, url, status, remaining):
        return (f'<tr><td class="status">{status}</td><td class="title">'
                f'<a href="{url}">Approved title - $150</a></td>'
                f'<td class="expdate">{remaining}</td><td class="postingID">{identifier}</td></tr>')

    def ou_card(identifier, label):
        return (f'<article><a href="/item/detail/{identifier}"><h3>Approved title</h3></a>'
                f'<div><span>$150.00</span> <span>{label}</span></div></article>')

    async def exercise():
        async with playwright.async_playwright() as api:
            browser = await api.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            context = await browser.new_context(offline=True)
            page = await context.new_page()
            cl_status, cl_expiry, show_cl_row = "Active", "29 days", True
            ou_status, show_other = "Under review", True
            offer_account = json.dumps({"props": {"pageProps": {"initialApolloState": {
                "ROOT_QUERY": {"me": {"__ref": "User:12345"}}, "User:12345": {"__typename": "User", "id": 12345},
            }}}})

            async def route_request(route):
                url = route.request.url
                status = 200
                if url == CRAIGSLIST_ACCOUNT:
                    other = cl_row("8011108123", CL_URL + "x", "Active", "29 days")
                    row = cl_row(CL_ID, CL_URL, cl_status, cl_expiry) if show_cl_row else ""
                    body = (f'<header><a href="/login/home">home of {EMAIL}</a><a href="/logout">log out</a></header>'
                            f'<table class="accthp_postings"><tbody>{other}{row}</tbody></table>')
                elif url == CL_URL:
                    if show_cl_row:
                        body = (f'<h1><span id="titletextonly">Approved title</span></h1>'
                                '<span class="postingtitle"><span class="price">$150</span></span>'
                                '<section id="postingbody">Approved description</section>'
                                f'<p class="postinginfo">post id: {CL_ID}</p><p class="postinginfo">'
                                f'<time datetime="{posted}">recently</time></p>')
                    else:
                        status, body = 404, "<h2>This posting has expired.</h2>"
                elif url == OFFERUP_HOME:
                    body = (f'<script id="__NEXT_DATA__" type="application/json">{offer_account}</script>'
                            '<header><button onclick="document.querySelector(\'nav\').hidden = false">'
                            'Profile menu</button><nav hidden><a href="/my-items">My items</a></nav></header>')
                elif url == OFFERUP_HOME + "my-items":
                    other = ou_card(OTHER_ID, "Active") if show_other else ""
                    body = f'<main><button>Active</button>{other}{ou_card(OFFER_ID, ou_status)}</main>'
                elif url == OFFER_URL:
                    body = ('<h1>Approved title</h1><div>Approved description</div>'
                            '<p>Posted about 1 minute ago in Auburn, WA</p><a href="/p/12345">Seller</a>')
                else:
                    status, body = 404, "<h2>Unavailable</h2>"
                await route.fulfill(status=status, body=body, content_type="text/html")

            await context.route("**/*", route_request)
            target = {"title": "Approved title", "price": "150.00", "description": "Approved description"}
            cl = await posting_status(page, FINGERPRINT, {**target, "remote_id": CL_ID})
            assert cl == {"remote_id": CL_ID, "url": CL_URL, "state": "active"}
            assert (await posting_status(page, FINGERPRINT, {**target, "submitted_at": submitted})) == cl
            cl_status, cl_expiry = "Expired", ""
            assert (await posting_status(page, FINGERPRINT, {"remote_id": CL_ID}))["state"] == "expired"
            show_cl_row = False
            assert await posting_status(page, FINGERPRINT, {"remote_id": CL_ID, "url": CL_URL}) == {
                **cl, "state": "expired",
            }
            assert not await my_items_status(page, PROFILE, {**target, "remote_id": OFFER_ID})
            ou_status = "Active"
            assert await my_items_status(page, PROFILE, {**target, "remote_id": OFFER_ID}) == {
                "remote_id": OFFER_ID, "url": OFFER_URL, "state": "active",
            }
            assert not await my_items_status(page, PROFILE, {**target, "submitted_at": submitted})
            show_other = False
            assert (await my_items_status(page, PROFILE, {**target, "submitted_at": submitted}))["remote_id"] == OFFER_ID
            ou_status = "Archived"
            assert (await my_items_status(page, PROFILE, {"remote_id": OFFER_ID}))["state"] == "ended"
            await browser.close()

    asyncio.run(exercise())
