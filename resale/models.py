import uuid
from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone


class Channel(models.TextChoices):
    EBAY = "ebay", "eBay US"
    REVERB = "reverb", "Reverb"
    ETSY = "etsy", "Etsy"
    FACEBOOK = "facebook", "Facebook Marketplace"
    MERCARI = "mercari", "Mercari"
    OFFERUP = "offerup", "OfferUp"
    VINTED = "vinted", "Vinted"
    POSHMARK = "poshmark", "Poshmark"
    DEPOP = "depop", "Depop"
    CRAIGSLIST = "craigslist", "Craigslist"


class SellerEnvironment(models.TextChoices):
    SANDBOX = "sandbox", "Sandbox"
    PRODUCTION = "production", "Production"


class ItemStatus(models.TextChoices):
    DRAFT = "draft", "Draft"
    REVIEW = "identity_review", "Identity review"
    PRICED = "priced", "Priced"
    READY = "ready", "Ready"
    PUBLISHING = "publishing", "Publishing"
    ACTIVE = "active", "Active"
    SOLD_PENDING = "sold_pending_delist", "Sold · endings pending"
    SOLD_CLOSED = "sold_closed", "Sold · closed"
    ATTENTION = "needs_attention", "Needs attention"
    ARCHIVED = "archived", "Archived"


class ItemKind(models.TextChoices):
    COMPONENT = "computer_component", "Computer component"
    GEAR = "music_gear", "Musical gear"
    CLOTHING = "clothing", "Clothing"
    OTHER = "other", "Other"


class ListingState(models.TextChoices):
    PUBLISHING = "publishing", "Publishing"
    DRAFT = "draft", "Remote draft"
    PENDING = "pending_verification", "Pending verification"
    ACTIVE = "active", "Active"
    ENDING = "ending", "Ending"
    ENDED = "ended", "Ended"
    SOLD = "sold", "Sold"
    UNKNOWN = "unknown", "Unknown"
    MANUAL = "requires_manual_action", "Manual action required"
    FAILED = "failed", "Failed"
    CANCELED = "canceled", "Canceled before publication"


class OperationState(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    PENDING = "pending_verification", "Pending verification"
    VERIFIED = "verified", "Verified"
    MANUAL = "manual_action", "Manual action required"
    FAILED = "failed", "Failed"
    CANCELED = "canceled", "Canceled"


class OperationKind(models.TextChoices):
    ANALYZE = "analyze", "Photo analysis"
    RESEARCH = "research", "Price research"
    PUBLISH = "publish", "Publish"
    END = "end", "End"
    SYNC = "sync", "Check status"
    INBOX = "inbox", "Refresh eBay inbox"
    OWNED_INVENTORY = "owned_inventory", "Read seller inventory"
    BROWSER_INBOX = "browser_inbox", "Refresh OfferUp inbox"
    OFFERUP_ACTION = "offerup_action", "Change OfferUp listing"
    WORKFLOW_TEST = "workflow_test", "Browser workflow dry run"
    DEMO_PUBLISH = "demo_publish", "Publish demo listing"
    DEMO_END = "demo_end", "End demo listing"
    DEMO_OPEN = "demo_open", "Open demo browser"
    DEMO_LOGIN = "demo_login", "Connect demo browser session"
    DEMO_RECORD = "demo_record", "Record demo browser step"


def money(**options):
    return models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0"))], **options)


def new_sku():
    return f"SH-{uuid.uuid4().hex[:16].upper()}"


class Item(models.Model):
    FROZEN = {ItemStatus.SOLD_PENDING, ItemStatus.SOLD_CLOSED, ItemStatus.ARCHIVED}
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    sku = models.CharField(max_length=40, default=new_sku)
    title = models.CharField(max_length=200, blank=True)
    category = models.CharField(max_length=30, choices=ItemKind, default=ItemKind.OTHER)
    condition = models.CharField(max_length=80, blank=True)
    condition_notes = models.TextField(blank=True)
    description = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    cost = money(null=True, blank=True)
    ask = money(null=True, blank=True)
    floor = money(null=True, blank=True)
    status = models.CharField(max_length=24, choices=ItemStatus, default=ItemStatus.DRAFT)
    facts = models.JSONField(default=dict, blank=True)
    marketplace_fields = models.JSONField(default=dict, blank=True)
    revision = models.PositiveIntegerField(default=0)
    version = models.PositiveIntegerField(default=0)
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    tags = models.ManyToManyField("Tag", blank=True)

    class Meta:
        ordering = ["-updated_at", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["owner", "sku"], name="owner_sku_unique"),
            models.CheckConstraint(condition=Q(floor__isnull=True) | Q(ask__isnull=True) | Q(ask__gte=models.F("floor")),
                                   name="item_ask_above_floor"),
        ]

    @property
    def frozen(self):
        return self.status in self.FROZEN

    def __str__(self):
        return self.title or "Untitled item"


class Tag(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    name = models.CharField(max_length=48)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "name"], name="owner_tag_unique")]


class Photo(models.Model):
    class Purpose(models.TextChoices):
        FRONT = "front", "Front"
        BACK = "back", "Back"
        LABEL = "label", "Label or barcode"
        FLAW = "flaw", "Flaw"
        ACCESSORY = "accessory", "Accessory"
        OTHER = "other", "Other"

    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name="photos")
    image = models.FileField(upload_to="items/%Y/%m")
    original = models.FileField(upload_to="originals/%Y/%m", blank=True)
    digest = models.CharField(max_length=64)
    position = models.PositiveSmallIntegerField()
    purpose = models.CharField(max_length=12, choices=Purpose, default=Purpose.OTHER)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "pk"]
        constraints = [models.UniqueConstraint(fields=["item", "digest"], name="unique_photo_digest")]


class Analysis(models.Model):
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name="analyses")
    revision = models.PositiveIntegerField()
    provider = models.CharField(max_length=20, default="openai")
    model = models.TextField()
    photo_hashes = models.JSONField(default=list)
    proposal = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class PriceSnapshot(models.Model):
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name="price_snapshots")
    revision = models.PositiveIntegerField()
    ask = money(null=True, blank=True)
    floor = money(null=True, blank=True)
    strategy = models.CharField(max_length=12, blank=True)
    evidence = models.JSONField(default=dict)
    research_notes = models.JSONField(default=list)
    research_profile = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["item", "revision"], name="unique_price_revision")]


class ComparableKind(models.TextChoices):
    SALE = "confirmed_sale", "Confirmed transaction"
    SOLD = "sold_display", "Displayed as sold"
    ASK = "active_ask", "Active asking price"
    MANUAL = "manual", "Owner-entered evidence"


class Comparable(models.Model):
    snapshot = models.ForeignKey(PriceSnapshot, on_delete=models.CASCADE, related_name="comparables")
    provider = models.CharField(max_length=24)
    source_id = models.CharField(max_length=140)
    url = models.URLField(max_length=800)
    title = models.CharField(max_length=300)
    identity = models.JSONField(default=dict)
    condition = models.CharField(max_length=100, blank=True)
    amount = money()
    shipping = money(null=True, blank=True)
    currency = models.CharField(max_length=3)
    kind = models.CharField(max_length=20, choices=ComparableKind)
    match_reason = models.CharField(max_length=300, blank=True)
    included = models.BooleanField(default=False)
    reviewed = models.BooleanField(default=False)
    listed_at = models.DateTimeField(null=True, blank=True)
    retrieved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["snapshot", "provider", "source_id"],
                                               name="unique_comparable_source")]


class Connection(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    channel = models.CharField(max_length=12, choices=Channel)
    account = models.CharField(max_length=160)
    environment = models.CharField(max_length=12, default="production")
    region = models.CharField(max_length=5, default="US")
    encrypted_credentials = models.TextField(blank=True)
    scopes = models.TextField(blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    enabled = models.BooleanField(default=True)
    defaults = models.JSONField(default=dict)
    oauth_client_id = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "channel", "environment", "account"], name="unique_market_account"),
            models.UniqueConstraint(fields=["owner", "channel"], condition=Q(enabled=True), name="unique_enabled_channel"),
        ]


class ListingDraft(models.Model):
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name="drafts")
    channel = models.CharField(max_length=12, choices=Channel)
    revision = models.PositiveIntegerField()
    snapshot = models.JSONField()
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Listing(models.Model):
    CLOSED = {ListingState.ENDED, ListingState.SOLD, ListingState.CANCELED}
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="listings")
    channel = models.CharField(max_length=12, choices=Channel)
    connection = models.ForeignKey(Connection, null=True, on_delete=models.PROTECT)
    draft = models.OneToOneField(ListingDraft, null=True, on_delete=models.PROTECT)
    browser_account = models.ForeignKey("BrowserWorkflowAccount", on_delete=models.RESTRICT, null=True, blank=True)
    remote_id = models.CharField(max_length=180, blank=True)
    url = models.URLField(max_length=800, blank=True)
    state = models.CharField(max_length=24, choices=ListingState)
    observed_state = models.CharField(max_length=24, choices=[
        *ListingState.choices, ("expired", "Expired"), ("removed", "Removed"), ("suspended", "Suspended"),
    ], blank=True)
    price = money(null=True, blank=True)
    verification_source = models.CharField(max_length=16, blank=True)
    last_verified_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=300, blank=True)
    version = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["channel", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["item", "channel"],
                                    condition=~Q(state__in=[ListingState.ENDED, ListingState.SOLD, ListingState.CANCELED]),
                                    name="one_open_listing_per_channel"),
            models.UniqueConstraint(fields=["connection", "remote_id"],
                                    condition=~Q(remote_id=""), name="unique_account_remote_listing"),
            models.UniqueConstraint(fields=["channel", "remote_id"], condition=Q(connection__isnull=True) & ~Q(remote_id=""),
                                    name="unique_assisted_remote_listing"),
        ]


class Sale(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="sales")
    source = models.CharField(max_length=10, default="owner")
    evidence = models.JSONField(default=dict)
    channel = models.CharField(max_length=12, choices=Channel, blank=True)
    price = money(null=True, blank=True)
    confirmed_at = models.DateTimeField(auto_now_add=True)
    canceled_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["item"], condition=Q(canceled_at__isnull=True),
                                               name="one_confirmed_sale_per_item")]


class WorkflowDefinition(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)


class BrowserWorkflowAccount(models.Model):
    DEMO = "demo_market"
    MARKETPLACES = [(DEMO, "Demo marketplace"), *Channel.choices]
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    marketplace = models.CharField(max_length=20, choices=MARKETPLACES)
    label = models.CharField(max_length=100)
    offerup_profile = models.URLField(max_length=200, blank=True)
    offerup_form_labels = models.JSONField(default=dict, blank=True)
    listing_defaults = models.JSONField(default=dict, blank=True)
    craigslist_identity = models.CharField(max_length=64, blank=True, editable=False)
    facebook_seller_id = models.CharField(max_length=32, blank=True, editable=False)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "marketplace", "label"], name="unique_browser_workflow_account"),
        ]

    def __str__(self):
        return self.label


class BrowserPermissionAttestation(models.Model):
    account = models.ForeignKey(BrowserWorkflowAccount, on_delete=models.CASCADE, related_name="permission_attestations")
    class Action(models.TextChoices):
        PUBLISH = "publish", "Prepare listings"
        CHECK = "check", "Check listing status"
        UPDATE = "update", "Verify listing edits"
        END = "end", "Verify listing removal"
        INBOX = "inbox", "Read inbox"
        INVENTORY = "inventory", "Read seller inventory"
        MARK_SOLD = "mark_sold", "Mark a listing sold on OfferUp"
        ARCHIVE = "archive", "Archive a listing on OfferUp"

    action = models.CharField(max_length=12, choices=Action)
    granted = models.BooleanField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    expires_on = models.DateField(null=True, blank=True)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-pk"]
        indexes = [models.Index(fields=["account", "action", "-id"])]


class WorkflowVersion(models.Model):
    definition = models.ForeignKey(WorkflowDefinition, on_delete=models.CASCADE, related_name="versions")
    revision = models.PositiveIntegerField()
    document = models.JSONField()
    digest = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-revision"]
        constraints = [models.UniqueConstraint(fields=["definition", "revision"], name="unique_workflow_revision")]


class BrowserWorkflowSession(models.Model):
    account = models.OneToOneField(BrowserWorkflowAccount, on_delete=models.CASCADE, related_name="browser_session")
    encrypted_state = models.TextField()
    remote_identity = models.URLField(max_length=200, blank=True, default="")
    verified_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    status_checks_until = models.DateTimeField(null=True, blank=True)


class WorkflowRecording(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    account = models.ForeignKey(BrowserWorkflowAccount, on_delete=models.CASCADE, related_name="recordings")
    fixture = models.CharField(max_length=20)
    events = models.JSONField(default=list)
    version = models.OneToOneField(WorkflowVersion, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Operation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    item = models.ForeignKey(Item, on_delete=models.SET_NULL, null=True, related_name="operations")
    listing = models.ForeignKey(Listing, on_delete=models.PROTECT, null=True, related_name="operations")
    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, null=True, related_name="operations")
    workflow_version = models.ForeignKey(WorkflowVersion, on_delete=models.PROTECT, null=True, related_name="runs")
    browser_account = models.ForeignKey(BrowserWorkflowAccount, on_delete=models.RESTRICT, null=True, blank=True)
    recording = models.ForeignKey(WorkflowRecording, on_delete=models.RESTRICT, null=True, blank=True, related_name="jobs")
    kind = models.CharField(max_length=16, choices=OperationKind)
    key = models.CharField(max_length=150, unique=True)
    state = models.CharField(max_length=24, choices=OperationState, default=OperationState.QUEUED)
    revision = models.PositiveIntegerField(default=0)
    payload = models.JSONField(default=dict)
    attempts = models.PositiveIntegerField(default=0)
    next_at = models.DateTimeField(null=True, default=timezone.now)
    lease = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    write_checkpoint = models.CharField(max_length=50, blank=True)
    message = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["state", "next_at"]), models.Index(fields=["state", "lease_until"])]


class WorkflowActivation(models.Model):
    definition = models.ForeignKey(WorkflowDefinition, on_delete=models.CASCADE, related_name="activations")
    test_run = models.ForeignKey(Operation, on_delete=models.RESTRICT, related_name="workflow_activations")
    activated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-pk"]


class DemoMarketplaceListing(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    account = models.ForeignKey(BrowserWorkflowAccount, on_delete=models.CASCADE, related_name="demo_listings")
    publish_operation = models.OneToOneField(Operation, on_delete=models.RESTRICT)
    title = models.CharField(max_length=200)
    fields = models.JSONField()
    photo_receipts = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)


class AuditEvent(models.Model):
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name="activity")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    action = models.CharField(max_length=60)
    source = models.CharField(max_length=16)
    details = models.JSONField(default=dict)
    at = models.DateTimeField(auto_now_add=True)


class BrowserInboxConfig(models.Model):
    account = models.OneToOneField(BrowserWorkflowAccount, on_delete=models.CASCADE, related_name="inbox_config")
    mapping = models.JSONField()
    profile = models.URLField(max_length=200)
    next_sync_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    state = models.CharField(max_length=24, default="configured")
    notice = models.CharField(max_length=240, blank=True)
    revision = models.PositiveIntegerField(default=1)


class Thread(models.Model):
    listing = models.ForeignKey(Listing, on_delete=models.SET_NULL, null=True, blank=True)
    connection = models.ForeignKey(Connection, on_delete=models.CASCADE, related_name="threads", null=True)
    browser_account = models.ForeignKey(BrowserWorkflowAccount, on_delete=models.CASCADE,
                                        related_name="inbox_threads", null=True)
    remote_key = models.CharField(max_length=64)
    subject = models.CharField(max_length=240)
    updated_at = models.DateTimeField()
    unread = models.BooleanField(default=False)

    class Meta:
        ordering = ["-updated_at"]
        constraints = [
            models.UniqueConstraint(fields=["connection", "remote_key"], name="unique_inbox_thread"),
            models.UniqueConstraint(fields=["browser_account", "remote_key"], name="unique_browser_inbox_thread"),
            models.CheckConstraint(
                condition=(Q(connection__isnull=False, browser_account__isnull=True)
                           | Q(connection__isnull=True, browser_account__isnull=False)),
                name="inbox_thread_has_one_account",
            ),
        ]

    @property
    def marketplace_label(self):
        return self.connection.get_channel_display() if self.connection_id else self.browser_account.get_marketplace_display()


class Message(models.Model):
    thread = models.ForeignKey(Thread, on_delete=models.CASCADE, related_name="messages")
    remote_id = models.CharField(max_length=120)
    body = models.TextField()
    sent_at = models.DateTimeField()

    class Meta:
        ordering = ["sent_at"]
        constraints = [models.UniqueConstraint(fields=["thread", "remote_id"], name="unique_inbox_message")]


class LoginWindow(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField()


class ItemRevision(models.Model):
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name="approved_revisions")
    revision = models.PositiveIntegerField()
    analysis = models.ForeignKey(Analysis, on_delete=models.SET_NULL, null=True)
    owner_facts = models.JSONField()
    confirmed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-revision"]
        constraints = [models.UniqueConstraint(fields=["item", "revision"], name="unique_owner_fact_revision")]


class OpenAIConfig(models.Model):
    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    model = models.TextField()
    daily_limit = models.PositiveIntegerField()
    encrypted_api_key = models.TextField(blank=True)


class MarketplaceOAuthConfig(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    channel = models.CharField(max_length=12, choices=[(channel.value, channel.label) for channel in (Channel.EBAY, Channel.ETSY)])
    environment = models.CharField(max_length=12, choices=SellerEnvironment)
    client_id = models.CharField(max_length=200, blank=True, default="")
    encrypted_client_secret = models.TextField(blank=True)
    runame = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "channel", "environment"], name="unique_oauth_app_environment"),
        ]


class MarketplaceEnvironment(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    channel = models.CharField(max_length=12, choices=[(channel.value, channel.label) for channel in (Channel.EBAY, Channel.REVERB)])
    environment = models.CharField(max_length=12, choices=SellerEnvironment)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "channel"], name="unique_marketplace_environment"),
        ]
