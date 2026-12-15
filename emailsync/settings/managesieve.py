"""ManageSieve client with the project's retry and error conventions."""

import ssl

from sievelib.managesieve import Client
from sievelib.managesieve import Error as ManageSieveError

from emailsync.errors import AuthError, PermanentError, TransientError
from emailsync.oauth import refresh_after_rejection
from emailsync.options import Endpoint


class _VerifiedTLSClient(Client):
    def __init__(self, *args, insecure_tls=False, **kwargs):
        self._insecure_tls = insecure_tls
        super().__init__(*args, **kwargs)

    def _Client__enable_ssl(self, keyfile=None, certfile=None):
        if not self._insecure_tls:
            return super()._Client__enable_ssl(keyfile, certfile)
        context = ssl._create_unverified_context()
        if certfile is not None:
            context.load_cert_chain(certfile, keyfile=keyfile)
        try:
            self.sock = context.wrap_socket(self.sock, server_hostname=self.srvhostname)
        except ssl.SSLError as exc:
            raise ManageSieveError(f"SSL error: {exc}") from exc


class ManageSieveClient:
    def __init__(self, endpoint: Endpoint):
        self.endpoint = endpoint
        self.client: Client | None = None
        self.sieve_capabilities: set[str] = set()

    def _new_client(self):
        return _VerifiedTLSClient(
            self.endpoint.host,
            srvport=self.endpoint.effective_port(),
            srvhostname=self.endpoint.host,
            insecure_tls=self.endpoint.insecure_tls,
        )

    @staticmethod
    def _server_message(client) -> str:
        parts = []
        for value in (getattr(client, "errcode", None), getattr(client, "errmsg", None)):
            if value:
                parts.append(value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value))
        return " ".join(parts) or "server rejected the request"

    @staticmethod
    def _is_network_error(exc: BaseException) -> bool:
        if isinstance(exc, (OSError, ssl.SSLError, TimeoutError, ConnectionError, EOFError)):
            return True
        message = str(exc).lower()
        return any(
            marker in message
            for marker in (
                "connection to server failed",
                "connection closed",
                "failed to read",
                "ssl error",
                "timed out",
            )
        )

    def _connect_client(self, password: str, authmech: str | None) -> Client:
        endpoint = self.endpoint
        client = self._new_client()
        try:
            connected = client.connect(
                login=endpoint.login_username or endpoint.username,
                password=password,
                authz_id=endpoint.authzid if authmech == "PLAIN" else "",
                starttls=endpoint.security == "starttls",
                ssl=endpoint.security == "ssl",
                authmech=authmech,
            )
            if not connected:
                raise AuthError(
                    f"ManageSieve login failed for {endpoint.username}@{endpoint.host}: "
                    f"{self._server_message(client)}"
                )
            return client
        except (AuthError, TransientError, PermanentError):
            self._close_client(client)
            raise
        except Exception as exc:
            self._close_client(client)
            if self._is_network_error(exc):
                raise TransientError(f"ManageSieve connection failed: {exc}") from exc
            if isinstance(exc, ManageSieveError):
                detail = self._server_message(client)
                if any(word in detail.lower() for word in ("auth", "login", "sasl", "mechanism")):
                    raise AuthError(
                        f"ManageSieve login failed for {endpoint.username}@{endpoint.host}: {detail}"
                    ) from exc
                raise PermanentError(f"ManageSieve connection failed: {detail}") from exc
            raise PermanentError(f"ManageSieve connection failed: {exc}") from exc

    @staticmethod
    def _close_client(client) -> None:
        sock = getattr(client, "sock", None)
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def connect(self) -> "ManageSieveClient":
        if not self.endpoint.host:
            raise PermanentError("ManageSieve host is required")
        endpoint = self.endpoint
        if endpoint.token_provider is not None:
            token = endpoint.token_provider.token()
            try:
                client = self._connect_client(token, "OAUTHBEARER")
            except AuthError:
                token = refresh_after_rejection(endpoint.token_provider, token)
                client = self._connect_client(token, "OAUTHBEARER")
        elif endpoint.token:
            client = self._connect_client(endpoint.token, "OAUTHBEARER")
        elif endpoint.authzid:
            client = self._connect_client(endpoint.password, "PLAIN")
        else:
            client = self._connect_client(endpoint.password, None)
        self.client = client
        try:
            self.sieve_capabilities = {
                str(capability).lower() for capability in client.get_sieve_capabilities()
            }
        except (KeyError, TypeError):
            self.sieve_capabilities = set()
        return self

    def close(self) -> None:
        client, self.client = self.client, None
        if client is None:
            return
        if getattr(client, "authenticated", False):
            try:
                client.logout()
            except Exception:
                pass
        self._close_client(client)

    def reconnect(self) -> None:
        self.close()
        self.connect()

    def has_capability(self, capability: str) -> bool:
        return capability.lower() in self.sieve_capabilities

    def scripts(self) -> list[dict]:
        if self.client is None:
            self.connect()
        assert self.client is not None
        try:
            active, names = self.client.listscripts()
        except Exception as exc:
            if self._is_network_error(exc):
                raise TransientError(f"ManageSieve LISTSCRIPTS failed: {exc}") from exc
            raise PermanentError(f"ManageSieve LISTSCRIPTS failed: {exc}") from exc
        if names is None:
            raise PermanentError(f"ManageSieve LISTSCRIPTS failed: {self._server_message(self.client)}")
        names = list(names)
        if active and active not in names:
            names.insert(0, active)
        scripts = []
        for name in names:
            try:
                content = self.client.getscript(name)
            except (AuthError, TransientError):
                raise
            except Exception as exc:
                if self._is_network_error(exc):
                    raise TransientError(f"ManageSieve GETSCRIPT failed for {name!r}: {exc}") from exc
                scripts.append(
                    {"name": name, "error": f"ManageSieve GETSCRIPT failed for {name!r}: {exc}"}
                )
                continue
            if content is None:
                scripts.append(
                    {
                        "name": name,
                        "error": (
                            f"ManageSieve GETSCRIPT failed for {name!r}: "
                            f"{self._server_message(self.client)}"
                        ),
                    }
                )
                continue
            scripts.append({"name": name, "content": content, "active": name == active})
        return scripts

    def put_script(self, name: str, content: str) -> bool:
        if self.client is None:
            self.connect()
        assert self.client is not None
        try:
            accepted = self.client.putscript(name, content)
        except Exception as exc:
            if self._is_network_error(exc):
                raise TransientError(f"ManageSieve PUTSCRIPT failed for {name!r}: {exc}") from exc
            raise PermanentError(f"ManageSieve PUTSCRIPT failed for {name!r}: {exc}") from exc
        if not accepted:
            raise PermanentError(
                f"ManageSieve PUTSCRIPT failed for {name!r}: {self._server_message(self.client)}"
            )
        return True

    def set_active(self, name: str) -> bool:
        if self.client is None:
            self.connect()
        assert self.client is not None
        try:
            accepted = self.client.setactive(name)
        except Exception as exc:
            if self._is_network_error(exc):
                raise TransientError(f"ManageSieve SETACTIVE failed for {name!r}: {exc}") from exc
            raise PermanentError(f"ManageSieve SETACTIVE failed for {name!r}: {exc}") from exc
        if not accepted:
            label = name or "(no script)"
            raise PermanentError(
                f"ManageSieve SETACTIVE failed for {label!r}: {self._server_message(self.client)}"
            )
        return True
