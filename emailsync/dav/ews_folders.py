"""Shared Exchange Web Services contacts and calendar folder traversal."""

from dataclasses import dataclass

from emailsync.connectors.ews import call_ews

_FOLDER_CLASSES = {"contacts": "ipf.contact", "calendars": "ipf.appointment"}


def _id(value):
    if value is None:
        return ""
    return str(getattr(value, "id", value) or "")


def _folder_path(folder, folders_by_id, root_id):
    parts = []
    current = folder
    seen = set()
    while current is not None:
        folder_id = _id(getattr(current, "id", None))
        if not folder_id or folder_id in seen or folder_id == root_id:
            break
        seen.add(folder_id)
        name = str(getattr(current, "name", None) or "").replace("/", "_").strip()
        if name:
            parts.append(name)
        parent_id = _id(getattr(current, "parent_folder_id", None))
        if not parent_id or parent_id == root_id:
            break
        current = folders_by_id.get(parent_id)
    return " › ".join(reversed(parts))


@dataclass(frozen=True)
class EwsDavFolder:
    id: str
    name: str
    folder: object


def walk_ews_folders(account, kind):
    if kind not in _FOLDER_CLASSES:
        raise ValueError("kind must be contacts or calendars")
    root = call_ews(lambda: account.msg_folder_root)
    folders = call_ews(lambda: list(root.walk()))
    folders_by_id = {_id(folder.id): folder for folder in folders if _id(getattr(folder, "id", None))}
    root_id = _id(getattr(root, "id", None))
    wanted_class = _FOLDER_CLASSES[kind]
    entries = []
    for folder in folders:
        folder_id = _id(getattr(folder, "id", None))
        folder_class = str(getattr(folder, "folder_class", None) or "").casefold()
        if not folder_id or not folder_class.startswith(wanted_class):
            continue
        name = _folder_path(folder, folders_by_id, root_id)
        if name:
            entries.append(EwsDavFolder(folder_id, name, folder))
    return sorted(entries, key=lambda entry: (entry.name.casefold(), entry.id))
