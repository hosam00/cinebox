"""Provider Manager for cinebox.
Handles provider registry, discovery, dynamic switching, and lifecycle management.
"""

from cinebox.config import configured_provider_id, get
from cinebox.providers_new.base import BaseProvider, ResolutionError
from cinebox.providers_new.imdb_su import ImdbSuProvider
from cinebox.providers_new.vidsrc import VidSrcProvider
from cinebox.utils import Log, check_stream_reachable_sync


class ProviderManager:
    """Registry and factory for all available providers."""

    _PROVIDERS: dict[str, type[BaseProvider]] = {
        "imdb_su": ImdbSuProvider,
        "vidsrc": VidSrcProvider,
    }

    _INSTANCES: dict[str, BaseProvider] = {}
    _ACTIVE_ID: str | None = None

    @classmethod
    def register_provider(cls, provider_id: str, provider_cls: type[BaseProvider]):
        """Register a new provider."""
        cls._PROVIDERS[provider_id.lower()] = provider_cls

    @classmethod
    def get_provider(cls, provider_id: str | None = None) -> BaseProvider:
        """Get an instantiated provider instance by ID (or currently active provider)."""
        pid = (provider_id or cls.get_active_provider_id()).lower()

        if pid not in cls._PROVIDERS:
            pid = "imdb_su"

        if pid not in cls._INSTANCES:
            provider_cls = cls._PROVIDERS[pid]
            cls._INSTANCES[pid] = provider_cls()

        return cls._INSTANCES[pid]

    @classmethod
    def set_active_provider(cls, provider_id: str):
        """Set the active default provider (invalid IDs are ignored)."""
        pid = str(provider_id or "").lower()
        if pid in cls._PROVIDERS:
            cls._ACTIVE_ID = pid

    @classmethod
    def get_active_provider_id(cls) -> str:
        """Get the current active provider ID.

        Falls back to the configured primary provider, then ``imdb_su``.
        """
        if cls._ACTIVE_ID in cls._PROVIDERS:
            return str(cls._ACTIVE_ID)
        configured = configured_provider_id().lower()
        return configured if configured in cls._PROVIDERS else "imdb_su"

    @classmethod
    def list_providers(cls) -> list[dict[str, str]]:
        """List all available providers with their metadata."""
        seen = set()
        providers = []
        for pid, p_cls in cls._PROVIDERS.items():
            if p_cls in seen:
                continue
            seen.add(p_cls)
            providers.append(
                {
                    "id": getattr(p_cls, "id", pid),
                    "name": getattr(p_cls, "name", pid.title()),
                    "description": getattr(p_cls, "description", ""),
                }
            )
        return providers

    @classmethod
    def get_available_providers(cls) -> list[dict[str, str]]:
        """Alias for list_providers for backward compatibility."""
        return cls.list_providers()

    @classmethod
    def get_provider_choices(cls) -> list[str]:
        """Get list of valid provider IDs."""
        return list(cls._PROVIDERS.keys())

    @classmethod
    def get_keyword_providers(cls) -> list[BaseProvider]:
        """Get providers that implement search()."""
        providers = []
        for pid in cls._PROVIDERS:
            provider_cls = cls._PROVIDERS[pid]
            if hasattr(provider_cls, "search"):
                providers.append(cls.get_provider(pid))
        return providers

    @classmethod
    def _build_fallback_chain(cls, active_id: str | None = None) -> list[str]:
        """Build ordered fallback chain: [primary] + [fallbacks if enabled]."""
        primary = (active_id or cls.get_active_provider_id()).lower()
        if primary not in cls._PROVIDERS:
            primary = "imdb_su"
        fallback_enabled = get("provider", "fallback_enabled", True)

        chain = [primary]
        if fallback_enabled:
            # Deterministic failover order, then any third-party providers.
            preferred = ["imdb_su", "vidsrc", *cls._PROVIDERS]
            for pid in preferred:
                if pid != primary and pid in cls._PROVIDERS and pid not in chain:
                    chain.append(pid)
        return chain

    @classmethod
    def resolve_with_fallback(
        cls,
        imdb_id: str,
        media_type,
        season: int | None = None,
        episode: int | None = None,
        active_provider_id: str | None = None,
    ):
        """Resolve stream with automatic failover across providers.

        Tries each provider in the fallback chain. For each provider:
        1. Calls provider.resolve()
        2. Validates the returned stream URL is reachable (not 403/404)
        3. If reachable, returns the StreamInfo
        4. If not reachable or provider raises, tries next provider

        Raises ResolutionError if all providers fail.
        """
        chain = cls._build_fallback_chain(active_provider_id)
        errors = []

        for pid in chain:
            stream = None
            try:
                provider = cls.get_provider(pid)
                Log.debug(f"Trying provider: {pid}")

                stream = provider.resolve(imdb_id, media_type, season, episode)

                if not stream or not stream.url:
                    errors.append(f"{pid}: returned empty stream")
                    Log.debug(f"Provider {pid} returned empty stream")
                    continue

                # Validate stream reachability
                if check_stream_reachable_sync(stream.url, stream.get_headers()):
                    Log.info(f"Stream resolved via {pid}")
                    return stream

                errors.append(f"{pid}: stream URL not reachable (403/404/timeout)")
                Log.debug(f"Provider {pid} stream unreachable: {stream.url}")
                # Release any local HLS proxy/temp files before failing over.
                try:
                    stream.cleanup()
                except Exception:  # noqa: BLE001 - best effort cleanup
                    pass
                stream = None

            except Exception as e:
                if stream is not None:
                    try:
                        stream.cleanup()
                    except Exception:  # noqa: BLE001 - best effort cleanup
                        pass
                errors.append(f"{pid}: {e}")
                Log.debug(f"Provider {pid} failed: {e}")
                continue

        # All providers failed
        raise ResolutionError(errors)
