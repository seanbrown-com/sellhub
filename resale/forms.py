from decimal import Decimal

from django import forms

from .models import Channel, ComparableKind, ItemKind, Photo, SellerEnvironment


class OpenAIKeyForm(forms.Form):
    api_key = forms.RegexField(
        r"^[\x21-\x7e]+\Z", max_length=512, required=False, label="API key",
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password", "spellcheck": "false"}),
        help_text="Leave blank to verify and keep the current key.",
    )


class OpenAIConfigForm(OpenAIKeyForm):
    model = forms.CharField(
        strip=False, label="Model ID", widget=forms.Select,
        help_text="Use a model that supports images and structured outputs.",
    )
    daily_limit = forms.IntegerField(
        min_value=0, max_value=2147483647, label="Analyses per 24 hours",
        help_text="Set to 0 to pause photo analysis.",
    )
    verification = forms.CharField(
        widget=forms.HiddenInput, strip=False,
        error_messages={"required": "Verify your API key before saving."},
    )


class MarketplaceOAuthForm(forms.Form):
    client_id = forms.RegexField(r"^[A-Za-z0-9_-]+\Z", max_length=200, label="Client ID")
    client_secret = forms.RegexField(
        r"^[\x21-\x7e]+\Z", max_length=1024, required=False, label="Client secret",
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password", "spellcheck": "false"}),
        help_text="Leave blank to keep the current secret for this app ID.",
    )

    def __init__(self, channel, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if channel == Channel.EBAY:
            self.fields["client_id"].label = "App ID (Client ID)"
            self.fields["client_secret"].label = "Cert ID (Client Secret)"
            self.fields["runame"] = forms.RegexField(
                r"^[A-Za-z0-9_.-]+\Z", max_length=200, required=False, label="RuName",
                help_text="Use the eBay redirect URL name for this keyset.",
            )
        else:
            self.fields["client_id"].label = "API keystring"
            self.fields["client_secret"].label = "Shared secret"


class MarketplaceEnvironmentForm(forms.Form):
    environment = forms.ChoiceField(choices=SellerEnvironment.choices)


class EbaySettingsForm(MarketplaceOAuthForm):
    environment = forms.ChoiceField(choices=SellerEnvironment.choices)
    credentials_environment = forms.ChoiceField(choices=SellerEnvironment.choices, widget=forms.HiddenInput)
    field_order = ["environment"]

    def __init__(self, *args, **kwargs):
        super().__init__(Channel.EBAY, *args, **kwargs)

    def clean(self):
        values = super().clean()
        environment = values.get("environment")
        loaded_environment = values.get("credentials_environment")
        if environment and loaded_environment and environment != loaded_environment:
            raise forms.ValidationError("Choose the environment again to load its credential fields.")
        return values


def usd(required=True):
    return forms.DecimalField(min_value=Decimal("0.01"), max_digits=12, decimal_places=2, required=required)


class FactsForm(forms.Form):
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    sku = forms.RegexField(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", max_length=40)
    title = forms.CharField(max_length=200)
    category = forms.ChoiceField(choices=ItemKind.choices)
    brand = forms.CharField(max_length=120, required=False)
    model = forms.CharField(max_length=120, required=False)
    part_number = forms.CharField(max_length=120, required=False, label="Manufacturer part number")
    variant = forms.CharField(max_length=120, required=False, label="Variant / capacity / edition")
    size = forms.CharField(max_length=120, required=False)
    color = forms.CharField(max_length=80, required=False)
    material = forms.CharField(max_length=120, required=False)
    barcode = forms.CharField(max_length=50, required=False, label="UPC or barcode")
    condition = forms.CharField(max_length=80)
    condition_notes = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), required=False, max_length=2000)
    tested = forms.ChoiceField(
        choices=[("", "Select a test status"), ("working", "Tested and working"), ("untested", "Untested"),
                 ("faulty", "Tested, with faults"), ("unknown", "Unknown or not applicable")],
        required=False, help_text="Confirm whether it was tested and what you found.",
    )
    accessories = forms.CharField(max_length=400, required=False)
    description = forms.CharField(widget=forms.Textarea(attrs={"rows": 4}), required=False, max_length=10000)
    tags = forms.CharField(required=False, max_length=300)
    cost = forms.DecimalField(min_value=0, max_digits=12, decimal_places=2, required=False,
                              label="What you paid (USD)", help_text="Optional purchase cost for your records.")
    notes = forms.CharField(widget=forms.Textarea(attrs={"rows": 2}), required=False, max_length=2000)
    confirmed = forms.BooleanField(label="I verified these facts and condition details")

    item_fields = ("sku", "title", "category", "condition", "condition_notes", "description", "cost", "notes")
    fact_fields = ("brand", "model", "part_number", "variant", "size", "color", "material", "barcode",
                   "tested", "accessories")

    def clean(self):
        values = super().clean()
        if values.get("category") == ItemKind.CLOTHING and not values.get("size"):
            self.add_error("size", "Enter the labeled size or explicitly enter Unknown.")
        if values.get("category") in {ItemKind.COMPONENT, ItemKind.GEAR} and not values.get("tested"):
            self.add_error("tested", "Confirm whether you tested the item.")
        return values

    def clean_tags(self):
        tags = sorted({tag.strip().lower() for tag in self.cleaned_data["tags"].split(",") if tag.strip()})
        if any(len(tag) > 48 for tag in tags):
            raise forms.ValidationError("Tags can be at most 48 characters each.")
        return tags


class PriceForm(forms.Form):
    revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    ask = usd()
    floor = usd()
    strategy = forms.ChoiceField(choices=[("manual", "Owner's price"), ("quick", "Quick"),
                                        ("balanced", "Balanced"), ("patient", "Patient")])

    def clean(self):
        values = super().clean()
        if "ask" in values and "floor" in values and values["floor"] > values["ask"]:
            self.add_error("floor", "The floor must be at or below the ask.")
        return values


class ComparableForm(forms.Form):
    url = forms.URLField(max_length=800, assume_scheme="https")
    title = forms.CharField(max_length=300)
    amount = usd()
    currency = forms.RegexField(r"^[A-Za-z]{3}$", initial="USD")
    condition = forms.CharField(max_length=100, required=False)
    kind = forms.ChoiceField(choices=[
        (ComparableKind.MANUAL, "Other owner-entered evidence"),
        (ComparableKind.SOLD, "Displayed as sold"),
        (ComparableKind.ASK, "Active asking price"),
    ])
    listed_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    match_reason = forms.CharField(max_length=300, required=False, label="Match or exclusion notes")


class PhotoMetaForm(forms.Form):
    purpose = forms.ChoiceField(choices=Photo.Purpose.choices, required=False)


class SaleForm(forms.Form):
    channel = forms.ChoiceField(choices=[("", "Unspecified"), *Channel.choices], required=False,
                                label="Sold on", widget=forms.Select(attrs={"id": "sale-channel"}))
    price = usd(required=False)
    price.widget.attrs["id"] = "sale-price"
    price.label = "Sale price (USD)"


class AssistedForm(forms.Form):
    channel = forms.ChoiceField(choices=Channel.choices)
    url = forms.URLField(max_length=800, assume_scheme="https", label="Listing URL")
    price = usd()
