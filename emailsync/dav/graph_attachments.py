"""Binary attachment retrieval for Microsoft Graph calendar events."""

import base64
import binascii
import logging
from urllib.parse import quote

from emailsync.connectors.graph import GraphNotFoundError

logger = logging.getLogger(__name__)


def fetch_event_attachments(client, user_path, event, max_bytes):
    if not event.get("hasAttachments"):
        return []

    event_id = str(event.get("id") or "")
    event_subject = str(event.get("subject") or event_id or "Untitled event")
    if not event_id:
        logger.warning("Skipping attachments for event %s: missing event ID.", event_subject)
        return []

    path = f"{user_path}/events/{quote(event_id, safe='')}/attachments"
    attachments = []
    for metadata in client.iter_values(path, {"$top": 100}):
        name = str(metadata.get("name") or metadata.get("id") or "attachment")

        def skip(reason, attachment_name=name):
            logger.warning(
                "Skipping attachment %s for event %s (%s): %s.",
                attachment_name,
                event_subject,
                event_id,
                reason,
            )

        inline = metadata.get("isInline")
        if inline is True or str(inline).casefold() in ("true", "1"):
            skip("inline attachments are not copied")
            continue
        if str(metadata.get("@odata.type") or "").casefold() != "#microsoft.graph.fileattachment":
            skip("only file attachments are copied")
            continue
        try:
            size = int(metadata.get("size"))
        except (TypeError, ValueError):
            size = None
        if size is not None and size > max_bytes:
            skip(f"file exceeds the {max_bytes // (1024 * 1024)} MiB limit")
            continue

        attachment_id = str(metadata.get("id") or "")
        if not attachment_id:
            skip("missing attachment ID")
            continue
        attachment_path = f"{path}/{quote(attachment_id, safe='')}"
        try:
            details = client.get(attachment_path)
        except GraphNotFoundError:
            skip("attachment was deleted before it could be downloaded")
            continue
        encoded = details.get("contentBytes")
        try:
            content = base64.b64decode("".join(str(encoded or "").split()), validate=True)
        except (binascii.Error, ValueError):
            skip("attachment content could not be decoded")
            continue
        if len(content) > max_bytes:
            skip(f"file exceeds the {max_bytes // (1024 * 1024)} MiB limit")
            continue
        attachments.append(
            (
                str(details.get("name") or name),
                str(details.get("contentType") or metadata.get("contentType") or "application/octet-stream"),
                content,
            )
        )
    return attachments
