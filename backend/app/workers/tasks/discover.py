"""
Task: Discover restaurants in a geographic area.

Prefers Geoapify Places with conditions=gluten_free (when configured),
then optionally fills from Google Places + Yelp up to max_restaurants.
"""

import asyncio
import logging
import re
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.workers.celery_app import celery_app
from app.config import get_settings
from app.models.restaurant import Restaurant

logger = logging.getLogger(__name__)


def _slugify(name: str, address: str) -> str:
    """Generate a URL-friendly slug from restaurant name + city."""
    raw = f"{name} {address.split(',')[0] if ',' in address else address}"
    slug = re.sub(r"[^\w\s-]", "", raw.lower())
    slug = re.sub(r"[\s_]+", "-", slug).strip("-")
    return slug[:600]


def _get_sync_session():
    """Create a sync SQLAlchemy session for Celery tasks."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    settings = get_settings()
    engine = create_engine(settings.database_url_sync, pool_pre_ping=True)
    SessionLocal = sessionmaker(bind=engine)
    return SessionLocal()


def _find_by_name(session: Session, name: str) -> Restaurant | None:
    return session.execute(
        select(Restaurant).where(Restaurant.name == name)
    ).scalar_one_or_none()


@celery_app.task(bind=True, max_retries=3, default_retry_delay=60)
def discover_restaurants_task(
    self,
    latitude: float,
    longitude: float,
    radius_m: int = 1500,
    max_restaurants: int = 2,
):
    """
    Discover restaurants near a location and store them in the database.
    Chains to scrape_photos for each newly discovered restaurant.

    max_restaurants hard-caps how many NEW restaurants enter the photo/OCR
    pipeline — critical for free-tier API keys.
    """
    logger.info(
        "Discovering restaurants near (%s, %s) radius=%dm max=%d",
        latitude, longitude, radius_m, max_restaurants,
    )

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    try:
        new_restaurant_ids = loop.run_until_complete(
            _discover_and_store(latitude, longitude, radius_m, max_restaurants)
        )
        logger.info("Discovered %d new restaurants (capped)", len(new_restaurant_ids))

        # Chain to photo scraping for each new restaurant
        from app.workers.tasks.scrape_photos import scrape_restaurant_photos_task

        for rest_id in new_restaurant_ids:
            scrape_restaurant_photos_task.delay(str(rest_id))

        return {
            "new_restaurants": len(new_restaurant_ids),
            "ids": [str(r) for r in new_restaurant_ids],
            "max_restaurants": max_restaurants,
        }

    except Exception as exc:
        logger.error("Discovery failed: %s", exc)
        raise self.retry(exc=exc)
    finally:
        loop.close()


async def _discover_and_store(
    latitude: float,
    longitude: float,
    radius_m: int,
    max_restaurants: int,
) -> list[uuid.UUID]:
    """Fetch from Geoapify (GF) then Google/Yelp; upsert respecting max_restaurants."""
    from app.integrations.geoapify import GeoapifyClient
    from app.integrations.google_places import GooglePlacesClient
    from app.integrations.yelp import YelpClient

    settings = get_settings()
    new_ids: list[uuid.UUID] = []
    session = _get_sync_session()

    try:
        # --- Geoapify GF-tagged catering (preferred, ~1 credit per lookup) ---
        if settings.discovery_prefer_geoapify_gf:
            geo_client = GeoapifyClient()
            if geo_client.configured:
                try:
                    places = await geo_client.search_gluten_free_places(
                        latitude,
                        longitude,
                        radius_m,
                        limit=min(max_restaurants, 20),
                    )
                    for place in places:
                        if len(new_ids) >= max_restaurants:
                            break

                        existing = session.execute(
                            select(Restaurant).where(
                                Restaurant.geoapify_place_id == place.place_id
                            )
                        ).scalar_one_or_none()

                        if existing is not None:
                            existing.geoapify_gluten_free = True
                            if place.gluten_free:
                                existing.gluten_mentioned_on_menu = True
                            continue

                        name_match = _find_by_name(session, place.name)
                        if name_match and name_match.geoapify_place_id is None:
                            name_match.geoapify_place_id = place.place_id
                            name_match.geoapify_gluten_free = True
                            name_match.gluten_mentioned_on_menu = True
                            continue

                        restaurant = Restaurant(
                            name=place.name,
                            address=place.address,
                            location=(
                                f"SRID=4326;POINT({place.longitude} {place.latitude})"
                            ),
                            geoapify_place_id=place.place_id,
                            geoapify_gluten_free=True,
                            gluten_mentioned_on_menu=True,
                            slug=_slugify(place.name, place.address),
                        )
                        session.add(restaurant)
                        session.flush()
                        new_ids.append(restaurant.id)
                except Exception as geo_exc:
                    logger.warning(
                        "Geoapify GF discovery skipped (non-fatal): %s", geo_exc
                    )
                finally:
                    await geo_client.close()
            else:
                logger.info("Geoapify skipped: GEOAPIFY_API_KEY not set")

        # --- Google Places (optional fill) ---
        if len(new_ids) < max_restaurants:
            google_client = GooglePlacesClient()
            try:
                results, _ = await google_client.nearby_search(
                    latitude, longitude, radius_m
                )
                for place in results:
                    if len(new_ids) >= max_restaurants:
                        break

                    existing = session.execute(
                        select(Restaurant).where(
                            Restaurant.google_place_id == place.place_id
                        )
                    ).scalar_one_or_none()

                    if existing is None:
                        name_match = _find_by_name(session, place.name)
                        if name_match and name_match.google_place_id is None:
                            name_match.google_place_id = place.place_id
                            continue

                        restaurant = Restaurant(
                            name=place.name,
                            address=place.address,
                            location=(
                                f"SRID=4326;POINT({place.longitude} {place.latitude})"
                            ),
                            google_place_id=place.place_id,
                            slug=_slugify(place.name, place.address),
                        )
                        session.add(restaurant)
                        session.flush()
                        new_ids.append(restaurant.id)
            except Exception as google_exc:
                logger.warning(
                    "Google discovery skipped (non-fatal): %s", google_exc
                )
            finally:
                await google_client.close()

        # --- Yelp (optional fill; merge yelp_id onto existing name matches) ---
        if len(new_ids) < max_restaurants:
            yelp_client = YelpClient()
            try:
                # Keep Yelp page small to conserve Fusion free-tier quota
                businesses = await yelp_client.search_businesses(
                    latitude,
                    longitude,
                    radius_m,
                    limit=min(10, max_restaurants * 3),
                )
                for biz in businesses:
                    existing = session.execute(
                        select(Restaurant).where(Restaurant.yelp_id == biz.yelp_id)
                    ).scalar_one_or_none()

                    if existing is None:
                        # Check if same restaurant was already added via Geoapify/Google
                        name_match = session.execute(
                            select(Restaurant).where(
                                Restaurant.name == biz.name,
                                Restaurant.yelp_id.is_(None),
                            )
                        ).scalar_one_or_none()

                        if name_match:
                            name_match.yelp_id = biz.yelp_id
                        elif len(new_ids) < max_restaurants:
                            restaurant = Restaurant(
                                name=biz.name,
                                address=biz.address,
                                location=(
                                    f"SRID=4326;POINT({biz.longitude} {biz.latitude})"
                                ),
                                yelp_id=biz.yelp_id,
                                slug=_slugify(biz.name, biz.address),
                            )
                            session.add(restaurant)
                            session.flush()
                            new_ids.append(restaurant.id)
            except Exception as yelp_exc:
                logger.warning(
                    "Yelp discovery skipped (non-fatal): %s", yelp_exc
                )
            finally:
                await yelp_client.close()

        session.commit()

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    return new_ids
