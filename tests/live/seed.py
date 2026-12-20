"""Seed or reset the deterministic live-provider corpus."""

import argparse
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from imapclient.imap_utf7 import decode as decode_imap_utf7

from emailsync.options import Endpoint
from tests.live.accounts import LiveAccounts, load_accounts
from tests.live.corpus import CORPUS, CORPUS_VERSION, MessageSpec
from tests.live.provider import imap_client


@dataclass
class SeedResult:
    new_messages: int = 0
    new_copies: int = 0
    skipped_messages: int = 0
    deleted_messages: int = 0
    removed_folders: int = 0


def _folder_name(value) -> str:
    if isinstance(value, bytes):
        return decode_imap_utf7(value)
    return str(value)


def _list_folders(client) -> set[str]:
    return {_folder_name(folder) for _flags, _delimiter, folder in client.list_folders()}


def _search_message(client, folder: str, header: str, value: str) -> list[int]:
    client.select_folder(folder)
    return [int(uid) for uid in client.search(["HEADER", header, value])]


def _ensure_folder(client, folder: str, known_folders: set[str]) -> None:
    if folder.upper() == "INBOX":
        return
    pieces = folder.split("/")
    for index in range(1, len(pieces) + 1):
        name = "/".join(pieces[:index])
        if name in known_folders:
            continue
        try:
            client.create_folder(name)
        except Exception:
            known_folders = _list_folders(client)
            if name not in known_folders:
                raise
        known_folders.add(name)


def _corpus_folders(provider: str, folder_prefix: str = "") -> list[str]:
    folders = set()
    for spec in CORPUS:
        if provider == "gmail":
            folders.update(spec.expected_gmail_labels)
        elif provider == "proton":
            primary = spec.folder
            if primary.upper() != "INBOX":
                folders.add(f"Folders/{primary}")
            folders.update(f"Labels/{label}" for label in spec.labels)
        else:
            folders.update(spec.expected_folders)
    if folder_prefix and provider == "imap":
        folders = {f"{folder_prefix}/{folder}" for folder in folders}
    if provider == "proton":
        parents = set()
        for folder in folders:
            parts = folder.split("/")
            for index in range(2, len(parts)):
                parents.add("/".join(parts[:index]))
        folders.update(parents)
    elif provider == "imap":
        parents = set()
        prefix_depth = len(folder_prefix.split("/")) if folder_prefix else 0
        for folder in folders:
            parts = folder.split("/")
            start = max(1, prefix_depth - 1) if prefix_depth else 1
            for index in range(start, len(parts)):
                parents.add("/".join(parts[:index]))
        folders.update(parents)
    return sorted(folders, key=lambda item: (item.count("/"), item), reverse=True)


def _append(client, folder: str, spec: MessageSpec) -> None:
    client.append(folder, spec.raw, flags=list(spec.expected_flags), msg_time=spec.date)


def _seed_generic(client, spec: MessageSpec, known_folders: set[str], folder_prefix: str = "") -> int:
    copies = 0
    for folder in spec.expected_folders:
        target = f"{folder_prefix}/{folder}" if folder_prefix else folder
        _ensure_folder(client, target, known_folders)
        if _search_message(client, target, "Message-ID", spec.message_id):
            continue
        _append(client, target, spec)
        copies += 1
    return copies


def _seed_gmail(client, spec: MessageSpec) -> int:
    target = "[Gmail]/All Mail" if spec.archived_only else "INBOX"
    uids = _search_message(client, "[Gmail]/All Mail", "Message-ID", spec.message_id)
    added = 0
    if not uids:
        _append(client, target, spec)
        added = 1
        uids = _search_message(client, "[Gmail]/All Mail", "Message-ID", spec.message_id)
    if uids and (spec.archived_only or spec.folder.upper() != "INBOX"):
        client.remove_gmail_labels(uids, ["\\Inbox"], silent=True)
    elif uids:
        client.add_gmail_labels(uids, ["\\Inbox"], silent=True)
    if uids and spec.expected_gmail_labels:
        client.add_gmail_labels(uids, list(spec.expected_gmail_labels), silent=True)
    return added


def _seed_proton(client, spec: MessageSpec, known_folders: set[str]) -> int:
    primary = "INBOX" if spec.folder.upper() == "INBOX" else f"Folders/{spec.folder}"
    _ensure_folder(client, primary, known_folders)
    copies = 0
    primary_uids = _search_message(client, primary, "Message-ID", spec.message_id)
    if not primary_uids:
        _append(client, primary, spec)
        copies += 1
        primary_uids = _search_message(client, primary, "Message-ID", spec.message_id)

    for label in spec.labels:
        target = f"Labels/{label}"
        _ensure_folder(client, target, known_folders)
        if _search_message(client, target, "Message-ID", spec.message_id):
            continue
        if primary_uids:
            client.select_folder(primary)
            client.copy(primary_uids, target)
            copies += 1
    return copies


def _reset(client, provider: str, result: SeedResult, folder_prefix: str = "") -> None:
    folders_to_scan = sorted(_list_folders(client))
    if folder_prefix and provider == "imap":
        folders_to_scan = [
            folder
            for folder in folders_to_scan
            if folder == folder_prefix or folder.startswith(folder_prefix + "/")
        ]
    for folder in folders_to_scan:
        try:
            uids = _search_message(client, folder, "X-EmailSync-Live", CORPUS_VERSION)
        except Exception:
            continue
        if not uids:
            continue
        client.select_folder(folder)
        client.delete_messages(uids)
        client.expunge()
        result.deleted_messages += len(uids)

    known_folders = _list_folders(client)
    for folder in _corpus_folders(provider, folder_prefix):
        if folder.upper() == "INBOX" or folder not in known_folders:
            continue
        try:
            client.select_folder(folder, readonly=True)
            if client.search(["ALL"]):
                continue
            client.delete_folder(folder)
            known_folders.discard(folder)
            result.removed_folders += 1
        except Exception:
            continue


def seed_corpus(
    provider: str,
    *,
    accounts: LiveAccounts | None = None,
    endpoint: Endpoint | None = None,
    reset: bool = False,
    dry_run: bool = False,
    work_dir: Path | None = None,
    folder_prefix: str = "",
) -> SeedResult:
    if provider not in ("gmail", "proton", "imap"):
        raise ValueError("Provider must be gmail, proton, or imap.")
    result = SeedResult()
    if dry_run:
        return result
    accounts = accounts or load_accounts()
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="emailsync-live-seed-") as directory:
            return seed_corpus(
                provider,
                accounts=accounts,
                endpoint=endpoint,
                reset=reset,
                work_dir=Path(directory),
                folder_prefix=folder_prefix,
            )
    work_dir.mkdir(parents=True, exist_ok=True)
    with imap_client(provider, accounts, work_dir, endpoint) as client:
        if reset:
            _reset(client, provider, result, folder_prefix)
            return result
        known_folders = _list_folders(client)
        for spec in CORPUS:
            if provider == "gmail":
                copies = _seed_gmail(client, spec)
            elif provider == "proton":
                copies = _seed_proton(client, spec, known_folders)
            else:
                copies = _seed_generic(client, spec, known_folders, folder_prefix)
            result.new_copies += copies
            if copies:
                result.new_messages += 1
            else:
                result.skipped_messages += 1
    return result


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("gmail", "proton", "imap"))
    parser.add_argument(
        "--reset",
        action="store_true",
        help="delete marked corpus messages and empty corpus folders without reseeding",
    )
    parser.add_argument("--dry-run", action="store_true", help="show the planned corpus without connecting")
    args = parser.parse_args(argv)
    try:
        result = seed_corpus(args.provider, reset=args.reset, dry_run=args.dry_run)
    except Exception as exc:
        print(f"Seeding failed ({type(exc).__name__}). Check the endpoint and credentials.", file=sys.stderr)
        return 1
    if args.dry_run:
        action = "reset" if args.reset else "seed"
        detail = f" ({len(CORPUS)} corpus messages)" if not args.reset else ""
        print(f"Dry run: would {action} the {args.provider} corpus{detail}.")
    else:
        print(
            f"{args.provider}: {result.new_messages} new messages "
            f"({result.new_copies} copies), {result.skipped_messages} already present, "
            f"{result.deleted_messages} deleted, {result.removed_folders} empty folders removed."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
