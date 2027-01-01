"""One AIOStreams client per configuration; '' is the env-defined default.

Named clients are built lazily through the client factory and kept for the
process lifetime (closed at shutdown). Mappings can only name
configurations that still exist — removal refuses while a mapping
references it — so a missing row here falls back to the default client
instead of erroring.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from .config_store import ConfigStore, NamedConfig
from .upstream import AIOStreamsClient


class UpstreamPool:
    def __init__(
        self,
        default: AIOStreamsClient,
        factory: Callable[[str, str], AIOStreamsClient],
        configs: ConfigStore,
        *,
        default_url: str,
        default_uuid: str,
    ):
        self._default = default
        self._factory = factory
        self._configs = configs
        self._default_url = default_url
        self._default_uuid = default_uuid
        self._cache: dict[str, AIOStreamsClient] = {}
        self._owned: list[AIOStreamsClient] = []
        self._lock = threading.Lock()

    def client(self, name: str) -> AIOStreamsClient:
        if not name:
            return self._default
        with self._lock:
            client = self._cache.get(name)
            if client is None:
                spec = self._configs.get(name)
                if spec is None:
                    return self._default
                client = self._factory(spec.url, spec.credential)
                self._cache[name] = client
                self._owned.append(client)
            return client

    def spec(self, name: str) -> NamedConfig | None:
        return self._configs.get(name) if name else None

    def uuid_for(self, name: str) -> str:
        spec = self.spec(name)
        return spec.uuid if spec else self._default_uuid

    def url_for(self, name: str) -> str:
        spec = self.spec(name)
        return spec.url if spec else self._default_url

    async def drop(self, name: str) -> None:
        """Forget a removed configuration's client and close it, so a
        later re-add with the same name (the credential-fix flow) builds
        a fresh one instead of serving the old URL or credential."""
        with self._lock:
            client = self._cache.pop(name, None)
            if client is not None:
                self._owned = [c for c in self._owned if c is not client]
        if client is not None:
            await client.aclose()

    async def aclose_owned(self) -> None:
        for client in self._owned:
            await client.aclose()
        self._owned.clear()
        self._cache.clear()
