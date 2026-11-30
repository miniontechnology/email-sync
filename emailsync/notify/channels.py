"""Email and webhook delivery for notification payload snapshots."""

import smtplib
import ssl
from email.message import EmailMessage

import httpx


def send_email(settings, payload) -> None:
    job = payload.get("job") or {}
    name = job.get("name")
    event = payload.get("event", "")
    status = {
        "failed": "Failed",
        "completed_with_errors": "Completed with errors",
        "review": "Needs review",
        "recovered": "Recovered",
        "completed": "Completed",
        "test": "Test notification",
    }.get(event)
    if status is None:
        status = (job.get("status") or "").replace("_", " ").title()
    message = EmailMessage()
    subject = f"{name}: {status}" if name and status else name or payload.get("title") or "Notification"
    message["Subject"] = f"[email-sync] {subject}"
    message["From"] = settings.email_from
    recipients = [address.strip() for address in settings.email_to.split(",") if address.strip()]
    if not recipients:
        raise ValueError("No email recipients are configured")
    message["To"] = ", ".join(recipients)
    message.set_content(payload.get("text") or payload.get("title") or "Email Sync notification")

    if settings.smtp_security == "ssl":
        with smtplib.SMTP_SSL(
            settings.smtp_host,
            settings.smtp_port,
            timeout=15,
            context=ssl.create_default_context(),
        ) as client:
            _login(client, settings)
            _send_message(client, settings, recipients, message)
    else:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as client:
            if settings.smtp_security == "starttls":
                client.ehlo()
                client.starttls(context=ssl.create_default_context())
                client.ehlo()
            _login(client, settings)
            _send_message(client, settings, recipients, message)


def _login(client, settings) -> None:
    if settings.smtp_username:
        client.login(settings.smtp_username, settings.smtp_password)


def _send_message(client, settings, recipients, message) -> None:
    refused = client.sendmail(settings.email_from, recipients, message.as_string())
    if refused:
        raise smtplib.SMTPRecipientsRefused(refused)


def webhook_request(settings, payload):
    event = payload.get("event", "")
    text = payload.get("text") or payload.get("title") or "Email Sync notification"
    headers = {}
    if settings.webhook_header_name and settings.webhook_header_value:
        headers[settings.webhook_header_name] = settings.webhook_header_value
    if settings.webhook_format == "ntfy":
        headers.update(
            {
                "Title": payload.get("title", "Email Sync"),
                "Priority": "high" if event in ("failed", "review") else "default",
                "Tags": "warning" if event in ("failed", "review") else "white_check_mark",
            }
        )
        return {"content": text, "headers": headers, "json": None}
    if settings.webhook_format == "discord":
        return {"content": None, "headers": headers, "json": {"content": text[:1900]}}
    if settings.webhook_format == "slack":
        return {"content": None, "headers": headers, "json": {"text": text}}
    return {"content": None, "headers": headers, "json": payload}


def send_webhook(settings, payload) -> None:
    request = webhook_request(settings, payload)
    response = httpx.post(
        settings.webhook_url,
        content=request["content"],
        json=request["json"],
        headers=request["headers"],
        timeout=15,
    )
    response.raise_for_status()


def send_notification(settings, channel: str, payload) -> None:
    if channel == "email":
        send_email(settings, payload)
    elif channel == "webhook":
        send_webhook(settings, payload)
    else:
        raise ValueError(f"Unsupported notification channel: {channel}")
