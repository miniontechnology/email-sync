"""Shared EWS mail-folder naming and role detection."""

from dataclasses import dataclass

from exchangelib.errors import ErrorFolderNotFound, ErrorItemNotFound

from emailsync.connectors.ews import call_ews
from emailsync.mail.folders import Folder

_SPECIAL_FOLDERS = {
    "inbox": ("inbox", None),
    "sent": ("sent", "\\Sent"),
    "trash": ("trash", "\\Trash"),
    "junk": ("junk", "\\Junk"),
    "drafts": ("drafts", "\\Drafts"),
    "archive": ("archive", "\\Archive"),
}

_SPECIAL_FLAGS = {
    "sent": "\\Sent",
    "trash": "\\Trash",
    "junk": "\\Junk",
    "drafts": "\\Drafts",
    "archive": "\\Archive",
}


@dataclass(frozen=True)
class EwsFolderEntry:
    name: str
    folder: object
    role: str | None
    flags: tuple[str, ...]
    distinguished: bool = False

    @property
    def selectable(self) -> bool:
        return True


def walk_ews_folders(account) -> list[EwsFolderEntry]:
    root = call_ews(lambda: account.msg_folder_root)
    folders = call_ews(lambda: list(root.walk()))
    by_id = {str(folder.id): folder for folder in folders if getattr(folder, "id", None)}
    root_id = str(getattr(root, "id", ""))
    distinguished = {}
    for role, (attribute, _flag) in _SPECIAL_FOLDERS.items():
        try:
            folder = call_ews(getattr, account, attribute)
        except (AttributeError, ErrorFolderNotFound, ErrorItemNotFound):
            continue
        if folder is not None and getattr(folder, "id", None):
            distinguished[str(folder.id)] = role

    def full_path(folder):
        names = []
        current = folder
        seen = set()
        while current is not None and str(getattr(current, "id", "")) not in seen:
            current_id = str(getattr(current, "id", ""))
            seen.add(current_id)
            name = str(getattr(current, "name", "") or "").replace("/", "_")
            if distinguished.get(current_id) == "inbox":
                name = "INBOX"
            if name:
                names.append(name)
            parent_ref = getattr(current, "parent_folder_id", None)
            parent_id = str(getattr(parent_ref, "id", "") or "")
            if not parent_id or parent_id == root_id:
                break
            current = by_id.get(parent_id)
        return "/".join(reversed(names))

    result = []
    for folder in folders:
        folder_class = getattr(folder, "folder_class", None)
        if folder_class is not None and not str(folder_class).startswith("IPF.Note"):
            continue
        folder_id = str(getattr(folder, "id", ""))
        role = distinguished.get(folder_id)
        name = full_path(folder)
        flags = []
        if role == "inbox":
            name = "INBOX"
        elif role in _SPECIAL_FLAGS:
            flags.append(_SPECIAL_FLAGS[role])
        elif name.rsplit("/", 1)[-1].casefold() in ("archive", "archives"):
            flags.append("\\Archive")
        display_folder = Folder(name=name, delimiter="/", flags=tuple(flags))
        result.append(
            EwsFolderEntry(
                name,
                folder,
                display_folder.role,
                tuple(flags),
                folder_id in distinguished,
            )
        )
    return result
