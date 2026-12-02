import hashlib
import html
import re
from collections import defaultdict
from xml.etree.ElementTree import Element, ParseError, SubElement, tostring

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import strip_tags

from .models import Listing, Message, Thread
from .providers.base import ProviderError, request
from .providers.ebay import api_host


def rows(response):
    try:
        root = fromstring(response)
        for element in root.iter():
            element.tag = element.tag.rsplit("}", 1)[-1]
    except (ValueError, ParseError, DefusedXmlException):
        raise ProviderError("eBay inbox returned invalid XML.") from None
    if root.findtext("Ack") not in {"Success", "Warning"}:
        raise ProviderError("eBay inbox could not be read with this account.")
    return [dict((child.tag, child.text or "") for child in row) for row in root.findall("./Messages/Message")
            if row.findtext("MessageID")]


def retrieve(connection, token):
    def call(detail, ids):
        root = Element("GetMyMessagesRequest", xmlns="urn:ebay:apis:eBLBaseComponents")
        SubElement(root, "DetailLevel").text = detail
        if ids:
            group = SubElement(root, "MessageIDs")
            for remote_id in ids:
                SubElement(group, "MessageID").text = remote_id
        response = request("POST", api_host(connection.environment) + "/ws/api.dll", raw=True,
                           headers={"X-EBAY-API-CALL-NAME": "GetMyMessages", "X-EBAY-API-SITEID": "0",
                                    "X-EBAY-API-COMPATIBILITY-LEVEL": "1457",
                                    "X-EBAY-API-IAF-TOKEN": token, "Content-Type": "text/xml"},
                           content=tostring(root, encoding="utf-8", xml_declaration=True))
        return rows(response.content)

    headers = call("ReturnHeaders", [])
    ids = [row["MessageID"] for row in headers[:100]]
    combined = {row["MessageID"]: row for row in headers[:100]}
    for offset in range(0, len(ids), 10):
        for row in call("ReturnMessages", ids[offset:offset + 10]):
            if row["MessageID"] in combined:
                combined[row["MessageID"]].update(row)
    return combined.values()


@transaction.atomic
def save_inbox(connection, records):
    grouped = defaultdict(list)
    for row in records:
        raw_subject = strip_tags(html.unescape(row.get("Subject", "")))
        subject = re.sub(r"^((re|fw|fwd):\s*)+", "", raw_subject.strip(), flags=re.I)[:240] or "eBay message"
        key = hashlib.sha256(f"{row.get('Sender', '')}\0{row.get('ItemID') or subject.lower()}".encode()).hexdigest()
        date = parse_datetime(row.get("ReceiveDate", "")) or timezone.now()
        text = strip_tags(html.unescape(row.get("Text") or raw_subject))[:10000]
        grouped[key].append((row, subject, date, text))
    environment = connection.environment
    site = "www.sandbox.ebay.com" if environment == "sandbox" else "www.ebay.com"
    listing_urls = {url: pk for pk, url in Listing.objects.filter(
        connection=connection, item__owner_id=connection.owner_id, verification_source="marketplace",
    ).exclude(url="").values_list("pk", "url")}
    for key, members in grouped.items():
        latest = max(members, key=lambda member: member[2])
        thread, _ = Thread.objects.get_or_create(connection=connection, remote_key=key, defaults={
            "subject": latest[1], "updated_at": latest[2],
        })
        for row, subject, date, text in members:
            Message.objects.update_or_create(thread=thread, remote_id=row["MessageID"][:120],
                                             defaults={"body": text, "sent_at": date})
        if latest[2] >= thread.updated_at:
            item_id = latest[0].get("ItemID", "")
            if isinstance(item_id, str) and re.fullmatch(r"[0-9]{1,32}", item_id):
                thread.listing_id = listing_urls.get(f"https://{site}/itm/{item_id}")
            thread.subject, thread.updated_at = latest[1], latest[2]
            thread.unread = any(row.get("Read", "").lower() == "false" for row, *_ in members)
            thread.save()
