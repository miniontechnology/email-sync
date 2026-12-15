"""Metadata and binary attachment retrieval for Microsoft Graph calendar events."""

import base64
import binascii
import logging
from urllib.parse import quote

from emailsync.connectors.graph import GraphNotFoundError

logger = logging.getLogger(__name__)

ATTACHMENT_METADATA_SELECT = "id,name,contentType,size,isInline"


def _event_context(event):
    event_id = str(event.get("id") or "")
    subject = str(event.get("subject") or event_id or "Untitled event")
    return event_id, subject


def _warn_skip(event_id, subject, name, reason):
    logger.warning(
        "Skipping attachment %s for event %s (%s): %s.",
        name,
        subject,
        event_id,
        reason,
    )


def list_event_attachment_metadata(client, user_path, event, max_bytes):
    if not event.get("hasAttachments"):
        return []

    event_id, subject = _event_context(event)
    if not event_id:
        logger.warning("Skipping attachments for event %s: missing event ID.", subject)
        return []

    path = f"{user_path}/events/{quote(event_id, safe='')}/attachments"
    attachments = []
    params = {"$top": 100, "$select": ATTACHMENT_METADATA_SELECT}
    for metadata in client.iter_values(path, params):
        name = str(metadata.get("name") or metadata.get("id") or "attachment")
        inline = metadata.get("isInline")
        if inline is True or str(inline).casefold() in ("true", "1"):
            _warn_skip(event_id, subject, name, "inline attachments are not copied")
            continue
        if str(metadata.get("@odata.type") or "").casefold() != "#microsoft.graph.fileattachment":
            _warn_skip(event_id, subject, name, "only file attachments are copied")
            continue
        try:
            size = int(metadata.get("size"))
        except (TypeError, ValueError):
            size = None
        if size is not None and size > max_bytes:
            _warn_skip(event_id, subject, name, f"file exceeds the {max_bytes // (1024 * 1024)} MiB limit")
            continue

        attachment_id = str(metadata.get("id") or "")
        if not attachment_id:
            _warn_skip(event_id, subject, name, "missing attachment ID")
            continue
        attachments.append(
            {
                "id": attachment_id,
                "name": name,
                "content_type": str(metadata.get("contentType") or "application/octet-stream"),
                "size": size,
                "event_id": event_id,
                "event_subject": subject,
            }
        )
    attachments.sort(key=lambda attachment: attachment["id"])
    return attachments


def download_event_attachment(client, user_path, event, metadata, max_bytes):
    event_id, subject = _event_context(event)
    name = str(metadata.get("name") or metadata.get("id") or "attachment")
    attachment_id = str(metadata.get("id") or "")
    if not event_id or not attachment_id:
        _warn_skip(event_id, subject, name, "missing event or attachment ID")
        return None

    path = f"{user_path}/events/{quote(event_id, safe='')}/attachments/{quote(attachment_id, safe='')}"
    try:
        details = client.get(path)
    except GraphNotFoundError:
        _warn_skip(event_id, subject, name, "attachment was deleted before it could be downloaded")
        return None

    encoded = details.get("contentBytes")
    try:
        content = base64.b64decode("".join(str(encoded or "").split()), validate=True)
    except (binascii.Error, ValueError):
        _warn_skip(event_id, subject, name, "attachment content could not be decoded")
        return None
    if len(content) > max_bytes:
        _warn_skip(event_id, subject, name, f"file exceeds the {max_bytes // (1024 * 1024)} MiB limit")
        return None
    return (
        str(details.get("name") or name),
        str(details.get("contentType") or metadata.get("content_type") or "application/octet-stream"),
        content,
    )
