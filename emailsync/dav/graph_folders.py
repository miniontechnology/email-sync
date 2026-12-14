"""Microsoft Graph contact-folder discovery."""

from urllib.parse import quote

from emailsync.connectors.graph import GraphNotFoundError


def contact_folder_entries(client, user_path):
    def sort_key(folder):
        return (
            str(folder.get("displayName") or "").casefold(),
            str(folder.get("id") or ""),
        )

    visited = set()
    entries = []

    def add_folder(folder, ancestors=(), parent_id=None, depth=0):
        folder_id = str(folder.get("id") or "")
        if folder_id and folder_id in visited:
            return
        if folder_id:
            visited.add(folder_id)
        display_name = str(folder.get("displayName") or folder_id or "Contacts")
        path_parts = (*ancestors, display_name)
        name = " › ".join(path_parts)
        entries.append(
            (
                name,
                {
                    "href": (f"{user_path}/contactFolders/{quote(folder_id, safe='')}/contacts"),
                    "id": folder.get("id"),
                    "folder_id": folder.get("id"),
                    "folder_name": display_name,
                    "parent_id": parent_id,
                    "path_parts": path_parts,
                    "displayname": folder.get("displayName") or "",
                },
            )
        )
        if not folder_id or depth >= 10:
            return
        try:
            children = list(
                client.iter_values(
                    f"{user_path}/contactFolders/{quote(folder_id, safe='')}/childFolders",
                    {"$top": 100},
                )
            )
        except GraphNotFoundError:
            return
        children.sort(key=sort_key)
        for child in children:
            add_folder(child, path_parts, folder_id, depth + 1)

    folders = list(client.iter_values(f"{user_path}/contactFolders", {"$top": 100}))
    folders.sort(key=sort_key)
    for folder in folders:
        add_folder(folder)
    return entries
