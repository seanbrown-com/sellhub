import json
from copy import deepcopy
from hashlib import sha256

from deploy.offerup_page import normalize_location
from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import MaxLengthValidator

from .channels import DIRECT, GUIDED
from .forms import usd
from .models import Channel, ItemKind, Listing, ListingDraft
from .providers.ebay import CONDITION_IDS
from .providers.facebook import CONDITIONS as FACEBOOK_CONDITIONS

TITLE_LENGTH = {"ebay": 80, "etsy": 140, "reverb": 100, "facebook": 100, "mercari": 80,
                "offerup": 60, "vinted": 100, "depop": 100, "poshmark": 80, "craigslist": 70}
ETSY_WHEN = ("made_to_order", "2020_2026", "2010_2019", "2007_2009", "2000_2006", "before_2007", "1990s",
             "1980s", "1970s", "1960s", "1950s", "1940s", "1930s", "1920s", "1910s", "1900s",
             "1800s", "1700s", "before_1700")
ETSY_VINTAGE_PERIODS = {"2000_2006", "before_2007", "1990s", "1980s", "1970s", "1960s", "1950s",
                        "1940s", "1930s", "1920s", "1910s", "1900s", "1800s", "1700s", "before_1700"}


class CraigslistDetailsForm(forms.Form):
    subarea = forms.CharField(max_length=120, required=False, label="Craigslist subarea",
                              help_text="Use the exact Craigslist label, such as Tacoma / Pierce. Leave blank if the site has no subareas.")
    zip_code = forms.RegexField(r"\A[0-9]{5}\Z", max_length=5, required=False, label="ZIP code",
                                help_text="Enter a five-digit ZIP code for browser preparation.")
    manufacturer = forms.CharField(max_length=120, required=False, label="Make / manufacturer",
                                   help_text="Defaults to the verified item brand.")
    model_number = forms.CharField(max_length=120, required=False, label="Model name / number",
                                   help_text="Defaults to the verified model or manufacturer part number.")
    dimensions = forms.CharField(max_length=120, required=False, label="Size / dimensions",
                                  help_text="Use physical dimensions when applicable.")
    condition_code = forms.ChoiceField(required=False, label="Craigslist condition", choices=[("", "Select condition"),
        *((value, value.capitalize()) for value in ("new", "like new", "excellent", "good", "fair", "salvage")),
    ])


def craigslist_defaults(item):
    facts = {key: str(item.facts.get(key) or "").strip() for key in ("brand", "model", "part_number")}
    facts = {key: value for key, value in facts.items() if value.casefold() not in {"unknown", "n/a", "not applicable"}}
    condition = " ".join(item.condition.lower().translate(str.maketrans("-(),:", "     ")).split()).removeprefix("used ")
    return {"manufacturer": facts.get("brand", ""), "model_number": facts.get("model") or facts.get("part_number", ""),
            "condition_code": condition if condition in dict(CraigslistDetailsForm.base_fields["condition_code"].choices) else ""}


def craigslist_details(item, snapshot):
    defaults = craigslist_defaults(item)
    return {field: snapshot.get(field) or defaults.get(field, "") for field in CraigslistDetailsForm.base_fields}


def master(item):
    if item.description:
        return item.description
    parts = [item.title]
    labels = {"brand": "Brand", "model": "Model", "part_number": "Part number", "variant": "Variant",
              "size": "Size", "color": "Color", "material": "Material", "accessories": "Includes"}
    parts.extend(f"{label}: {item.facts[key]}" for key, label in labels.items() if item.facts.get(key))
    parts.append(f"Condition: {item.condition}")
    if item.condition_notes:
        parts.append(item.condition_notes)
    tested = {"working": "Owner tested and confirmed it works.", "untested": "Untested.",
              "faulty": "Owner tested and observed faults."}.get(item.facts.get("tested"))
    if tested:
        parts.append(tested)
    return "\n".join(parts)


def eligibility(item, channel):
    if channel == Channel.REVERB:
        return item.category == ItemKind.GEAR and all(item.facts.get(key, "").lower() not in {"", "unknown"}
                                                      for key in ("brand", "model"))
    return True


GUIDED_FIELDS = {
    "condition_label": "Condition", "brand": "Brand", "size": "Size", "color": "Color",
    "parcel": "Packed dimensions or parcel size",
}


def guided_defaults(item):
    return {key: value for key, value in {
        "condition_label": item.condition, "brand": item.facts.get("brand"),
        "size": item.facts.get("size"), "color": item.facts.get("color"),
    }.items() if isinstance(value, str) and value.strip().casefold() not in {"", "unknown", "n/a", "not applicable"}}


def preview(item, channel, defaults):
    shipping = "Platform shipping" if channel in DIRECT else "Owner selects on marketplace"
    if channel == Channel.FACEBOOK:
        shipping = "Local pickup"
    return {
        "title": item.title[:TITLE_LENGTH[channel]], "body": master(item), "price": str(item.ask),
        "category": defaults.get("category", ""),
        "condition_code": defaults.get("condition_code", "") if channel == Channel.FACEBOOK else "",
        "shipping": shipping,
        **{key: defaults.get(key, "") for key in ("location", "location_zip", "fulfillment", "payment", "return_policy",
                                                   "shipping_profile", "processing_profile")},
        **(craigslist_defaults(item) if channel == Channel.CRAIGSLIST else {}),
        **(guided_defaults(item) if channel in GUIDED else {}),
        **({key: value for key, value in defaults.items() if key in {"local_market", "subarea", "zip_code"}}
           if channel == Channel.CRAIGSLIST else {}),
        **{key: value for key, value in item.marketplace_fields.get(channel, {}).items()
           if key not in {"title", "body", "price"}},
    }


def make_drafts(item, connections):
    if not item.approved_at or not item.ask or not item.floor or not item.photos.exists():
        raise ValidationError("Confirm details, photos, ask and floor before preparing listings.")
    ListingDraft.objects.filter(item=item, approved_at__isnull=True).delete()
    open_channels = set(item.listings.exclude(state__in=Listing.CLOSED).values_list("channel", flat=True))
    ListingDraft.objects.bulk_create([
        ListingDraft(item=item, channel=channel, revision=item.revision,
                     snapshot=preview(item, channel, connections.get(channel, {}))) for channel in Channel.values if channel not in open_channels
    ])


class FacebookListingFields(forms.Form):
    category = forms.RegexField(r"\A[1-9][0-9]{4,31}\Z", max_length=32, required=False, label="Facebook category ID")
    condition_code = forms.ChoiceField(choices=[("", "Choose a condition"), *FACEBOOK_CONDITIONS], required=False,
                                      label="Facebook condition")
    location = forms.CharField(max_length=100, required=False, label="Facebook listing location",
                               help_text="Enter the city and state displayed in Facebook's listing composer.")


class DraftForm(forms.Form):
    title = forms.CharField()
    body = forms.CharField(max_length=10000, label="Description", widget=forms.Textarea(attrs={"rows": 4}))
    price = usd()
    category = forms.CharField(max_length=120, required=False, label="Marketplace category or category ID")

    def __init__(self, channel, *args, **kwargs):
        self.channel = channel
        super().__init__(*args, **kwargs)
        self.fields["title"].max_length = TITLE_LENGTH[channel]
        self.fields["title"].validators.append(MaxLengthValidator(TITLE_LENGTH[channel]))
        self.fields["title"].widget.attrs["maxlength"] = TITLE_LENGTH[channel]
        if channel in DIRECT:
            self.fields["category"] = forms.RegexField(r"^[a-zA-Z0-9_-]+$" if channel == Channel.REVERB else r"^[0-9]+$",
                                                       max_length=60, label="Marketplace category ID")
        if channel == Channel.EBAY:
            self.fields["condition_code"] = forms.ChoiceField(choices=[("", "Select an approved condition"),
                *((value, value.replace("_", " ").title()) for value in CONDITION_IDS)])
            self.fields["aspects"] = forms.JSONField(label='eBay item specifics (JSON, e.g. {"Brand": ["Zildjian"]})',
                                                     widget=forms.Textarea(attrs={"rows": 3}))
            for key, label in (("location", "US merchant location key"), ("fulfillment", "Fulfillment policy ID"),
                               ("payment", "Payment policy ID"), ("return_policy", "Return policy ID")):
                self.fields[key] = forms.RegexField(r"^[A-Za-z0-9_-]+$", max_length=100, label=label)
        if channel == Channel.REVERB:
            self.fields["condition_code"] = forms.RegexField(r"^[A-Za-z0-9_-]+$", max_length=60, label="Reverb condition UUID")
        if channel in {Channel.REVERB, Channel.ETSY}:
            self.fields["shipping_profile"] = forms.RegexField(r"^[0-9]+$", max_length=30, label="Shipping profile ID")
        if channel == Channel.ETSY:
            self.fields["processing_profile"] = forms.RegexField(r"^[0-9]+$", max_length=30, label="Processing profile ID")
            self.fields["eligibility"] = forms.ChoiceField(choices=[("", "Choose eligible item type"), ("made", "Made by seller"),
                ("designed", "Designed by seller"), ("vintage", "Vintage (verified to be at least 20 years old)"),
                ("supply", "Eligible craft supply")])
            self.fields["who_made"] = forms.ChoiceField(choices=[("", "Select maker"), ("i_did", "I did"),
                ("collective", "My shop"), ("someone_else", "Someone else")])
            self.fields["when_made"] = forms.ChoiceField(choices=[("", "Select verified period"), *((p, p.replace("_", "–")) for p in ETSY_WHEN)])
            self.fields["production_partner"] = forms.RegexField(r"^\d+$", max_length=30, required=False,
                                                                  label="Disclosed production partner ID")
        if channel == Channel.CRAIGSLIST:
            self.fields["category"].required = True
            self.fields["category"].label = "Craigslist category label"
            self.fields["local_market"] = forms.CharField(max_length=120, label="Local Craigslist market or area")
            self.fields.update(deepcopy(CraigslistDetailsForm.base_fields))
        if channel == Channel.OFFERUP:
            del self.fields["category"]
            self.fields["location"] = forms.CharField(max_length=100, required=False, label="Listing city and state",
                                                        help_text="Uses the seller’s listing location when left blank.")
            self.fields["location_zip"] = forms.RegexField(r"\A[0-9]{5}\Z", max_length=5, required=False,
                                                           label="Listing ZIP code")
        if channel == Channel.FACEBOOK:
            self.fields.update(deepcopy(FacebookListingFields.base_fields))
        if channel in GUIDED:
            for key, label in GUIDED_FIELDS.items():
                self.fields[key] = forms.CharField(max_length=120, label=label, required=False)
        if channel not in {*DIRECT, Channel.CRAIGSLIST, Channel.OFFERUP}:
            self.fields["shipping"] = forms.ChoiceField(choices=[("Owner selects on marketplace", "Decide at posting"),
                ("Shipping", "Shipping"), ("Local pickup", "Local pickup"), ("Shipping or local pickup", "Either")])
        if channel == Channel.FACEBOOK:
            self.fields["shipping"].required = False
            self.fields["shipping"].widget = forms.HiddenInput()

    def clean_location(self):
        value = self.cleaned_data["location"]
        if self.channel != Channel.OFFERUP or not value:
            return value
        location = normalize_location(value)
        if not location:
            raise ValidationError("Enter a city and two-letter state abbreviation, such as Auburn, WA.")
        return location

    def clean_aspects(self):
        values = self.cleaned_data["aspects"]
        if values is None and not self.fields["aspects"].required:
            return {}
        if (not isinstance(values, dict) or len(values) > 70
                or any(not isinstance(v, list) or not v or len(v) > 30 or len(k) > 100
                       or any(not isinstance(s, str) or not s.strip() or len(s) > 200 for s in v)
                       for k, v in values.items())):
            raise ValidationError("Enter item specifics as names mapped to lists of approved text values.")
        return values


    def clean(self):
        values = super().clean()
        if self.channel != Channel.ETSY:
            return values
        kind, maker, period = (values.get(key) for key in ("eligibility", "who_made", "when_made"))
        if kind in {"made", "designed"} and maker not in {"i_did", "collective"}:
            self.add_error("who_made", "Choose the seller or seller's shop for seller-made or seller-designed items.")
        if kind == "designed" and not values.get("production_partner"):
            self.add_error("production_partner", "Enter the disclosed production partner ID.")
        if kind == "vintage" and period not in ETSY_VINTAGE_PERIODS:
            self.add_error("when_made", "Choose an eligible vintage manufacturing period.")
        if period == "made_to_order" and kind not in {"made", "designed"}:
            self.add_error("when_made", "Made-to-order is available for eligible seller-made or designed items.")
        return values


def draft_digest(draft):
    return sha256(json.dumps(draft.snapshot, sort_keys=True).encode()).hexdigest()


def item_marketplace_form(channel, item, data=None):
    defaults = guided_defaults(item) if channel in GUIDED else {}
    form = DraftForm(channel, data, prefix=f"facts-{channel}",
                     initial={**defaults, **item.marketplace_fields.get(channel, {})})
    for name in ("title", "body", "price"):
        del form.fields[name]
    if channel == Channel.FACEBOOK:
        del form.fields["shipping"]
    for field in form.fields.values():
        field.required = False
    return form
