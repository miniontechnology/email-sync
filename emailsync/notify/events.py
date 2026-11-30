"""Pure rules for deciding whether a finished migration should notify."""


def decide(state, status, in_review, recurring, settings) -> str | None:
    state = state or {}
    last_status = state.get("last_status") if state else None
    if status == "cancelled":
        return None
    if status == "paused":
        return "review" if in_review and settings.on_review and last_status != "review" else None
    if in_review and settings.on_review and last_status != "review":
        return "review"
    if status == "failed":
        return "failed" if settings.on_failed and last_status != "failed" else None
    if status == "completed_with_errors":
        return (
            "completed_with_errors" if settings.on_errors and last_status != "completed_with_errors" else None
        )
    if status == "completed":
        if last_status in ("failed", "completed_with_errors", "review") and settings.on_failed:
            return "recovered"
        if settings.on_success == "every":
            return "completed"
        if settings.on_success == "milestones" and (not recurring or not state.get("success_notified")):
            return "completed"
    return None
