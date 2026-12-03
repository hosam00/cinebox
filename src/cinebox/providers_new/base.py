"""Base Provider Interface for cinebox.
Defines the standard abstract contract for multi-provider support.
"""

from abc import ABC, abstractmethod

from ..models import AnimeResult, Episode, MediaType, SearchResult, StreamInfo


class BaseProvider(ABC):
    """Abstract Base Class that every provider must implement."""

    id: str = "base"
    name: str = "Base Provider"
    description: str = "Base abstract provider"

    # Set of supported features. Subclasses can customize this set.
    # Standard feature keys: "search", "movies", "tv", "latest", "popular",
    # "featured", "genres". Catalog data comes from cinebox.catalog, so every
    # IMDb-backed provider gets these by default.
    supported_features: set[str] = {
        "search",
        "movies",
        "tv",
        "latest",
        "popular",
        "featured",
        "genres",
    }

    def supports(self, feature: str) -> bool:
        """Check if the provider supports a given feature."""
        feats = getattr(self, "supported_features", None)
        if feats is None:
            feats = getattr(self, "features", None)
        if feats is None:
            return True
        return feature in feats

    @abstractmethod
    def search(self, query: str, media_type: MediaType | None = None) -> list[SearchResult]:
        """Search for movies/TV by keyword or title."""
        pass

    @abstractmethod
    def resolve(
        self,
        imdb_id: str,
        media_type: MediaType,
        season: int | None = None,
        episode: int | None = None,
    ) -> StreamInfo:
        """Resolve a playable stream URL for the given title."""
        pass

    @abstractmethod
    def get_anime_details(self, anime_id: str) -> AnimeResult | None:
        """Fetch rich metadata, synopsis, genre tags, and info for an anime/movie."""
        pass

    @abstractmethod
    def get_episodes(self, anime_id: str) -> list[Episode]:
        """Fetch all available episodes for a TV show."""
        pass

    def get_episode_map(self, imdb_id: str) -> dict[str, list[str]]:
        """Get episode map for TV shows. Returns dict of season -> list of episodes."""
        return {}

    def get_latest_episodes(self, limit: int = 20) -> list[Episode]:
        """Fetch recent newly released episodes across all anime."""
        return []

    def get_pinned_anime(self, limit: int = 20) -> list[AnimeResult]:
        """Fetch pinned / spotlight / top featured anime."""
        return []

    def get_trending_anime(self, from_index: int = 0, limit: int = 20) -> list[AnimeResult]:
        """Fetch popular / trending anime."""
        return []

    def get_top_rated_anime(
        self, from_index: int = 0, limit: int = 20, rate_tier: str = "9-10"
    ) -> list[AnimeResult]:
        """Fetch masterpiece / top rated anime."""
        return []

    def get_movies(self, from_index: int = 0, limit: int = 20) -> list[AnimeResult]:
        """Fetch anime movies collection."""
        return []

    def get_genre_anime(
        self, genre_slug: str, from_index: int = 0, limit: int = 20
    ) -> list[AnimeResult]:
        """Fetch anime by genre category."""
        return []

    def get_studio_anime(
        self, studio_name: str, from_index: int = 0, limit: int = 20
    ) -> list[AnimeResult]:
        """Fetch anime produced by a studio."""
        return []

    def get_anime_list(
        self,
        filter_type: str = "",
        filter_data: str = "",
        anime_type: str = "SERIES",
        from_index: int = 0,
        limit: int = 30,
    ) -> list[AnimeResult]:
        """Unified query dispatcher for generic lists."""
        return []


class ProviderError(Exception):
    """Base exception for provider errors."""

    pass


class ResolutionError(ProviderError):
    """Raised when the whole provider chain fails to resolve a stream."""

    def __init__(self, errors: list[str] | None = None) -> None:
        self.errors = list(errors or [])
        detail = "\n".join(f"  ✗ {e}" for e in self.errors) or "  no provider attempted"
        super().__init__(f"No provider could resolve this title.\n{detail}")
