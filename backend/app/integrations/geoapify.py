"""Geoapify Places API — gluten-free catering discovery.

Docs: https://apidocs.geoapify.com/docs/places/
Uses categories + conditions=gluten_free. Free tier: ~1 credit per Places lookup.
"""

import logging
from dataclasses import dataclass, field

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

PLACES_URL = "https://api.geoapify.com/v2/places"

# Broad catering parent — conditions=gluten_free already narrows tightly.
# Subcategories (restaurant/cafe/fast_food) miss some GF-tagged venues.
DEFAULT_CATEGORIES = "catering"
DEFAULT_CONDITIONS = "gluten_free"


@dataclass
class GeoapifyPlace:
    place_id: str
    name: str
    address: str
    latitude: float
    longitude: float
    categories: list[str] = field(default_factory=list)
    gluten_free: bool = False


class GeoapifyClient:
    """Client for Geoapify Places API (GF-filtered catering search)."""

    def __init__(self, api_key: str | None = None):
        settings = get_settings()
        self.api_key = (api_key or settings.geoapify_api_key or "").strip()
        self._client: httpx.AsyncClient | None = None

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def search_gluten_free_places(
        self,
        latitude: float,
        longitude: float,
        radius_m: int = 10000,
        limit: int = 20,
        categories: str | None = None,
        conditions: str | None = None,
    ) -> list[GeoapifyPlace]:
        """
        Search catering places tagged gluten_free near a point.

        Geoapify filter uses lon,lat order: circle:lon,lat,radiusMeters
        One Places request ≈ 1 credit on the free tier.
        """
        if not self.api_key:
            raise ValueError("GEOAPIFY_API_KEY is not configured")

        settings = get_settings()
        cats = categories or settings.geoapify_categories or DEFAULT_CATEGORIES
        conds = conditions or settings.geoapify_conditions or DEFAULT_CONDITIONS
        # Cap radius to a sensible free-tier search area (Geoapify circle is meters)
        radius = max(1, min(int(radius_m), 50000))
        limit = max(1, min(int(limit), 100))

        params = {
            "categories": cats,
            "conditions": conds,
            "filter": f"circle:{longitude},{latitude},{radius}",
            "bias": f"proximity:{longitude},{latitude}",
            "limit": limit,
            "apiKey": self.api_key,
        }

        client = await self._get_client()
        for attempt in range(3):
            try:
                resp = await client.get(PLACES_URL, params=params)
                resp.raise_for_status()
                data = resp.json()
                break
            except (httpx.HTTPStatusError, httpx.RequestError) as exc:
                logger.warning(
                    "Geoapify places attempt %d failed: %s", attempt + 1, exc
                )
                if attempt == 2:
                    raise

        results: list[GeoapifyPlace] = []
        for feature in data.get("features", []):
            props = feature.get("properties") or {}
            coords = (feature.get("geometry") or {}).get("coordinates") or [0, 0]
            # GeoJSON Point: [lon, lat]
            lon = float(coords[0]) if len(coords) > 0 else float(props.get("lon") or 0)
            lat = float(coords[1]) if len(coords) > 1 else float(props.get("lat") or 0)
            cats_list = list(props.get("categories") or [])
            name = (props.get("name") or props.get("address_line1") or "").strip()
            if not name:
                continue
            address = (
                props.get("formatted")
                or ", ".join(
                    p
                    for p in [
                        props.get("address_line1"),
                        props.get("city"),
                        props.get("state"),
                        props.get("postcode"),
                    ]
                    if p
                )
                or "Unknown"
            )
            place_id = props.get("place_id") or ""
            if not place_id:
                continue
            gluten_free = (
                "gluten_free" in cats_list
                or any(str(c).endswith("gluten_free") for c in cats_list)
                or "gluten_free" in (conds or "")
            )
            results.append(
                GeoapifyPlace(
                    place_id=place_id,
                    name=name,
                    address=address,
                    latitude=lat,
                    longitude=lon,
                    categories=cats_list,
                    gluten_free=gluten_free,
                )
            )

        logger.info(
            "Geoapify GF search returned %d places (limit=%d radius=%dm)",
            len(results),
            limit,
            radius,
        )
        return results
