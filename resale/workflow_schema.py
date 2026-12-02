import hashlib
import json
import re

from django.core.exceptions import ValidationError

from .workflow_upload import default_upload, validate_upload


DEMO_ORIGIN = "https://marketplace-demo.invalid"
DEMO_PATH = "/sell/new"
MAX_DOCUMENT = 24_000
FIXTURES = {"cymbal": "Cymbal", "gpu": "Graphics card", "clothing": "Clothing"}
TEXT_BINDINGS = ("listing.title", "listing.description", "listing.price_usd")
CATEGORIES = {"gear": "Music gear", "electronics": "Electronics", "clothing": "Clothing", "other": "Other"}
TRANSFORMS = {"trim": "Trim surrounding whitespace", "single_spaces": "Collapse title whitespace",
              "usd": "Format price to two decimal places"}
BINDING_TRANSFORMS = {"listing.title": ("trim", "single_spaces"), "listing.description": ("trim",),
                      "listing.price_usd": ("usd",)}
CHOICE_BINDINGS = ("listing.category_code", "listing.condition_code")
BINDINGS = {"fill": TEXT_BINDINGS, "assert_value": TEXT_BINDINGS + CHOICE_BINDINGS,
            "select_option": CHOICE_BINDINGS, "set_files": ("listing.photo_files",)}
LOCATOR_KEYS = {
    "label": {"strategy", "value"}, "test_id": {"strategy", "value"}, "role": {"strategy", "role", "value"},
}
STEP_KEYS = {
    "navigate": {"path"}, "fill": {"locator", "bind"}, "select_option": {"locator", "bind"},
    "set_files": {"locator", "bind"},
    "upload_photos": {"locator", "bind", "mode", "batch", "max_count", "completion"}, "assert_value": {"locator", "bind"},
    "assert_visible": {"locator"}, "click": {"locator", "safety_class"}, "verify": {"method"},
}


def validate_document(document):
    if not isinstance(document, dict) or set(document) != {"schema_version", "marketplace", "action",
                                                           "allowed_origins", "steps"}:
        raise ValidationError("Use the supported workflow JSON fields shown in the example.")
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise ValidationError("Use workflow schema version 1.")
    if (document["marketplace"] != "demo_market" or document["action"] != "publish"
            or document["allowed_origins"] != [DEMO_ORIGIN]):
        raise ValidationError("Dry runs accept only the built-in demo marketplace and publish workflow.")
    steps = document["steps"]
    if not isinstance(steps, list) or not 4 <= len(steps) <= 24:
        raise ValidationError("A workflow must have between 4 and 24 steps.")

    seen = set()
    for index, step in enumerate(steps):
        label = f"Step {index + 1}"
        if not isinstance(step, dict) or not isinstance(step.get("id"), str):
            raise ValidationError(f"{label} needs an ID.")
        step_id, action = step["id"], step.get("action")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", step_id) or step_id in seen:
            raise ValidationError(f"{label} needs a unique lowercase step ID.")
        seen.add(step_id)
        if not isinstance(action, str) or action not in STEP_KEYS:
            raise ValidationError(f"{label} has an unsupported action.")
        required = STEP_KEYS[action] | {"id", "action"}
        optional = {"category"} if action in BINDINGS else set()
        if action == "fill":
            optional.add("transform")
        if action == "upload_photos":
            optional.add("constraints")
        if not required <= step.keys() or step.keys() - required - optional:
            raise ValidationError(f"{label} has unsupported fields.")
        if action == "upload_photos":
            validate_upload(step, label)
        if "category" in step and (not isinstance(step["category"], str) or step["category"] not in CATEGORIES):
            raise ValidationError(f"{label} has an unsupported category condition.")
        if "locator" in step:
            validate_locator(step["locator"], label)
        if action in BINDINGS and step["bind"] not in BINDINGS[action]:
            raise ValidationError(f"{label} has an unsupported listing field binding.")
        if "transform" in step and step["transform"] not in BINDING_TRANSFORMS.get(step["bind"], ()):
            raise ValidationError(f"{label} has an unsupported transform for this binding.")
        if action == "navigate" and (index != 0 or step["path"] != DEMO_PATH):
            raise ValidationError("The first step must open the built-in demo form.")
        if action == "click":
            if step["safety_class"] not in ("draft_write", "final_submit"):
                raise ValidationError(f"{label} has an unsupported click safety class.")
            if step["safety_class"] == "final_submit" and index != len(steps) - 2:
                raise ValidationError("Place final submit immediately before verification.")
        if action == "verify" and (index != len(steps) - 1 or step["method"] != "provider_owned_listing"):
            raise ValidationError("Use the demo listing readback as the final step.")

    if (steps[0]["action"] != "navigate" or steps[-2].get("safety_class") != "final_submit"
            or steps[-1]["action"] != "verify"):
        raise ValidationError("Include navigation, final submit, and a separate verification step.")
    if sum(step["action"] in {"set_files", "upload_photos"} for step in steps) > 1:
        raise ValidationError("Use one approved photo upload step per demo form.")
    return document


def validate_locator(locator, label):
    strategy = locator.get("strategy") if isinstance(locator, dict) else None
    if not isinstance(strategy, str) or strategy not in LOCATOR_KEYS or set(locator) != LOCATOR_KEYS[strategy]:
        raise ValidationError(f"{label} needs a label, test ID, or role locator.")
    value = locator["value"]
    if not isinstance(value, str) or not 1 <= len(value) <= 100 or not value.isprintable() or not value.strip():
        raise ValidationError(f"{label} needs a nonempty locator name.")
    if strategy == "role" and locator["role"] not in ("button", "heading", "textbox", "combobox"):
        raise ValidationError(f"{label} has an unsupported locator role.")


def canonical_json(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def workflow_digest(document):
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


EXAMPLE_WORKFLOW = {
    "schema_version": 1, "marketplace": "demo_market", "action": "publish", "allowed_origins": [DEMO_ORIGIN],
    "steps": [
        {"id": "open_form", "action": "navigate", "path": DEMO_PATH},
        {"id": "title", "action": "fill", "locator": {"strategy": "label", "value": "Title"}, "bind": "listing.title"},
        {"id": "description", "action": "fill", "locator": {"strategy": "label", "value": "Description"},
         "bind": "listing.description"},
        {"id": "price", "action": "fill", "locator": {"strategy": "label", "value": "Price"}, "bind": "listing.price_usd"},
        {"id": "category", "action": "select_option", "locator": {"strategy": "label", "value": "Category"},
         "bind": "listing.category_code"},
        {"id": "condition", "action": "select_option", "locator": {"strategy": "label", "value": "Condition"},
         "bind": "listing.condition_code"},
        {"id": "photos", **default_upload({"strategy": "test_id", "value": "photos"})},
        {"id": "check_price", "action": "assert_value", "locator": {"strategy": "label", "value": "Price"},
         "bind": "listing.price_usd"},
        {"id": "publish", "action": "click", "locator": {"strategy": "role", "role": "button", "value": "Publish"},
         "safety_class": "final_submit"},
        {"id": "readback", "action": "verify", "method": "provider_owned_listing"},
    ],
}
