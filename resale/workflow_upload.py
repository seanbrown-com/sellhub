from dataclasses import dataclass
from io import BytesIO
from time import monotonic

from django.core.exceptions import ValidationError
from PIL import Image


APPROVED_PHOTOS = "listing.approved_photos"
UPLOAD_CONSTRAINTS = {"max_width": 2200, "max_height": 2200, "max_bytes": 5_242_880,
                      "formats": ["JPEG", "PNG"]}
DEMO_COMPLETION = {"ready": "photo-upload-ready", "error": "photo-upload-error",
                   "busy": "photo-upload-busy", "timeout_ms": 8_000, "stable_ms": 120}


class UploadError(Exception):
    def __init__(self, code, message, *, attached=0, verified=0):
        super().__init__(f"{code} · {message}")
        self.code, self.attached, self.verified = code, attached, verified


@dataclass(frozen=True)
class UploadReceipt:
    count: int
    media_ids: tuple
    elapsed_ms: int


def validate_upload(step, label):
    if step["bind"] != APPROVED_PHOTOS or step["mode"] not in ("input", "file_chooser"):
        raise ValidationError(f"{label} must select approved photos through an input or a file chooser.")
    if step["batch"] not in ("multiple", "single") or type(step["max_count"]) is not int or not 1 <= step["max_count"] <= 12:
        raise ValidationError(f"{label} needs a supported selection mode and a maximum from 1 to 12.")
    constraints = step.get("constraints", UPLOAD_CONSTRAINTS)
    if (not isinstance(constraints, dict) or set(constraints) != set(UPLOAD_CONSTRAINTS)
            or any(type(constraints[k]) is not int or not 1 <= constraints[k] <= UPLOAD_CONSTRAINTS[k]
                   for k in ("max_width", "max_height", "max_bytes"))
            or not isinstance(constraints["formats"], list) or not constraints["formats"]
            or any(value not in UPLOAD_CONSTRAINTS["formats"] for value in constraints["formats"])):
        raise ValidationError(f"{label} has unsupported photo dimensions, size, or formats.")
    from .workflow_schema import validate_locator

    completion = step["completion"]
    if not isinstance(completion, dict) or set(completion) != {"ready", "busy", "error", "timeout_ms", "stable_ms"}:
        raise ValidationError(f"{label} needs completion, busy and error selectors.")
    for signal in ("ready", "busy", "error"):
        validate_locator({"strategy": "test_id", "value": completion[signal]}, label)
    if len({completion[name] for name in ("ready", "busy", "error")}) != 3:
        raise ValidationError(f"{label} must use distinct completion selectors.")
    if (type(completion["timeout_ms"]) is not int or not 500 <= completion["timeout_ms"] <= 30_000
            or type(completion["stable_ms"]) is not int or not 0 <= completion["stable_ms"] <= 1000
            or completion["stable_ms"] >= completion["timeout_ms"]):
        raise ValidationError(f"{label} needs a bounded upload timeout and a shorter stability window.")


def default_upload(locator):
    return {"action": "upload_photos", "bind": APPROVED_PHOTOS, "locator": locator, "mode": "input",
            "batch": "multiple", "max_count": 12, "completion": dict(DEMO_COMPLETION),
            "constraints": {**UPLOAD_CONSTRAINTS, "formats": list(UPLOAD_CONSTRAINTS["formats"])}}


PHOTO_SIGNALS = """({rules, expected, windowKey}) => {
    const nodes = (key) => [...document.querySelectorAll('[data-testid]')].filter(
        node => node.dataset.testid === rules[key] && node.getClientRects().length && !node.hidden && getComputedStyle(node).visibility !== 'hidden');
    const media = nodes('ready').map(node => node.dataset.mediaId);
    const ready = media.length === expected && new Set(media).size === expected &&
        media.every(id => /^[a-zA-Z0-9_-]{1,100}$/.test(id || ''));
    if (nodes('error').some(node => node.dataset.uploadError === 'network')) {
        return {state: 'interrupted', count: media.length};
    }
    if (nodes('error').length || media.length > expected) return {state: 'rejected', count: media.length};
    if (!ready || nodes('busy').length) {
        delete window[windowKey];
        return false;
    }
    window[windowKey] ??= performance.now();
    return performance.now() - window[windowKey] >= rules.stable_ms && {state: 'ready', media};
}"""


def wait_for_upload(page, rules, expected, started):
    from playwright.sync_api import TimeoutError

    remaining = rules["timeout_ms"] - int(1000 * (monotonic() - started))
    try:
        if remaining <= 0:
            raise TimeoutError("Upload budget used")
        receipt = page.wait_for_function(
            PHOTO_SIGNALS, timeout=remaining,
            arg={"rules": rules, "expected": expected, "windowKey": f"sellhubUpload{started}_{expected}"},
        ).json_value()
    except TimeoutError:
        raise UploadError("UPLOAD_UNVERIFIED", "Upload confirmation did not arrive. Check the draft before retrying.",
                          attached=expected) from None
    if receipt["state"] == "interrupted":
        raise UploadError("UPLOAD_UNVERIFIED", "The upload connection was interrupted. Check the draft before retrying.",
                          attached=expected, verified=receipt["count"])
    if receipt["state"] != "ready":
        raise UploadError("UPLOAD_PARTIAL" if receipt["count"] else "UPLOAD_REJECTED",
                          "The site rejected all or part of the approved photos. Review the draft before retrying.",
                          attached=expected, verified=receipt["count"])
    return tuple(receipt["media"])


def execute_upload(page, locator, files, step):
    from playwright.sync_api import Error

    count = len(files)
    if not 1 <= count <= step["max_count"]:
        raise UploadError("PHOTO_LIMIT_EXCEEDED", "Use the approved selection within the configured photo limit.")
    constraints = step.get("constraints", UPLOAD_CONSTRAINTS)
    for position, photo in enumerate(files, 1):
        if len(photo["buffer"]) > constraints["max_bytes"]:
            raise UploadError("PHOTO_TOO_LARGE", f"Photo {position} exceeds the configured byte limit.")
        try:
            with Image.open(BytesIO(photo["buffer"]), formats=constraints["formats"]) as image:
                if image.width > constraints["max_width"] or image.height > constraints["max_height"]:
                    raise UploadError("PHOTO_TOO_LARGE", f"Photo {position} exceeds the configured dimensions.")
        except (OSError, ValueError):
            raise UploadError("FORMAT_UNSUPPORTED", f"Photo {position} does not use an allowed format.") from None
    rules = step["completion"]
    if any(page.get_by_test_id(rules[key]).count() for key in ("ready", "busy", "error")):
        raise UploadError("UPLOAD_UNVERIFIED", "Use a fresh draft or reconcile the existing photo set before uploading.")
    started = monotonic()
    batches = [[photo] for photo in files] if step["batch"] == "single" else [files]
    attached = 0
    media = ()
    try:
        for batch in batches:
            remaining = rules["timeout_ms"] - int(1000 * (monotonic() - started))
            if remaining <= 0:
                raise UploadError("UPLOAD_TIMED_OUT", "The total upload time limit elapsed.", attached=attached)
            if locator.count() != 1:
                raise UploadError("FILE_INPUT_NOT_FOUND", "Identify one input or file chooser trigger.")
            if step["mode"] == "file_chooser":
                if not locator.evaluate("(element) => element.matches('button[type=button]')"):
                    raise UploadError("FILE_INPUT_NOT_FOUND", "Choose the dedicated Add Photos button.")
                with page.expect_file_chooser(timeout=remaining) as event:
                    locator.click(timeout=remaining)
                target = event.value
                multiple = target.is_multiple()
                set_files = target.set_files
            else:
                if locator.get_attribute("type") != "file":
                    raise UploadError("FILE_INPUT_NOT_FOUND", "Choose an actual HTML file input.")
                multiple = locator.get_attribute("multiple") is not None
                set_files = locator.set_input_files
            if len(batch) > 1 and not multiple:
                raise UploadError("SINGLE_FILE_INPUT", "Configure the step to attach one photo at a time.")
            set_files(batch, timeout=remaining)
            attached += len(batch)
            media = wait_for_upload(page, rules, attached, started)
    except Error:
        raise UploadError("UPLOAD_UNVERIFIED", "The browser upload was interrupted. Reconcile the draft before retrying.",
                          attached=attached, verified=len(media)) from None
    return UploadReceipt(count, media, int(1000 * (monotonic() - started)))
