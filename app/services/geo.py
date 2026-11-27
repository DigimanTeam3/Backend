"""Geo helpers: great-circle distance and the Seoul coordinate sanity box (INV-5)."""

import math

EARTH_RADIUS_METERS = 6_371_000

# Seoul bounding box used to validate Open API coordinates (INV-5).
SEOUL_LAT_MIN, SEOUL_LAT_MAX = 37.35, 37.75
SEOUL_LNG_MIN, SEOUL_LNG_MAX = 126.70, 127.25


def haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    """Distance between two WGS84 points in whole meters (haversine, rounded)."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    c = 2 * math.asin(min(1.0, math.sqrt(a)))
    return round(EARTH_RADIUS_METERS * c)


def is_valid_seoul_coord(lat: float | None, lng: float | None) -> bool:
    """True when both values are present and inside the Seoul box."""
    if lat is None or lng is None:
        return False
    return SEOUL_LAT_MIN <= lat <= SEOUL_LAT_MAX and SEOUL_LNG_MIN <= lng <= SEOUL_LNG_MAX
