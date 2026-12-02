"""Multipart fixture for the bundled browser marketplace."""
import json
from email import policy
from email.parser import BytesParser
from hashlib import sha256

from .workflow_schema import DEMO_ORIGIN


PHOTO_URL = DEMO_ORIGIN + "/sell/photos"


def demo_media_id(file):
    return sha256(file["name"].encode() + b"\0" + file["buffer"]).hexdigest()


class DemoMedia:
    def __init__(self, files, scenario="ready"):
        self.files = files
        self.scenario = scenario
        self.ids = []

    def serve(self, route):
        request = route.request
        if request.url != PHOTO_URL or request.method != "POST":
            return False
        raw = request.post_data_buffer or b""
        content_type = request.header_value("content-type") or ""
        if not content_type.startswith("multipart/form-data;") or len(raw) > 22 * 1024 * 1024:
            route.fulfill(status=400, json={"error": True})
            return True
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + raw,
        )
        parts = list(message.iter_parts())
        start = len(self.ids)
        pending = self.files[start:start + len(parts)]
        valid = bool(parts and len(parts) == len(pending) and all(
            part.get_param("name", header="content-disposition") == "photo" and part.get_filename() == file["name"]
            and part.get_content_type() == file["mimeType"] and part.get_payload(decode=True) == file["buffer"]
            for part, file in zip(parts, pending, strict=True)
        ))
        if not valid or self.scenario == "rejected":
            route.fulfill(status=422, json={"error": True})
            return True
        if self.scenario == "interrupted":
            route.abort()
            return True
        ids = [demo_media_id(file) for file in pending]
        if self.scenario == "partial":
            ids = ids[:1] if len(ids) > 1 else []
        self.ids.extend(ids)
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"ids": ids, "error": self.scenario == "partial",
                                       "withhold": self.scenario == "unverified"}))
        return True
