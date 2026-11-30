"""Persistent raw server-state cache for incremental mail indexing."""


class MailCache:
    def __init__(self, store, job_id: int, side: str, *, full: bool, log=None):
        self.store = store
        self.job_id = job_id
        self.side = side
        self.full = full
        self.log = log or (lambda _message: None)
        self.rebuilt = set()
        self.logged_fallbacks = set()

    def folder(self, name: str) -> dict | None:
        return self.store.get_mail_cache_folder(self.job_id, self.side, name)

    def items(self, name: str) -> dict[str, dict]:
        return self.store.get_mail_cache_items(self.job_id, self.side, name)

    def commit(self, name: str, **kwargs) -> None:
        self.store.commit_mail_cache(self.job_id, self.side, name, **kwargs)

    def needs_full_rebuild(self, name: str) -> bool:
        return self.full and name not in self.rebuilt

    def mark_rebuilt(self, name: str) -> None:
        self.rebuilt.add(name)

    def fallback(self, name: str, reason: str) -> None:
        key = ("*", reason) if reason == "server doesn't support change tracking" else (name, reason)
        if key in self.logged_fallbacks:
            return
        self.logged_fallbacks.add(key)
        self.log(f"Quick-check fallback for {name}: {reason}")
