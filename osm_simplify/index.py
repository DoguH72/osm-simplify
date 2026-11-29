import math
from dataclasses import replace
from itertools import chain
from typing import Dict, Iterator, List, Optional, Tuple
from osm_simplify.models import Place, PlaceList

EARTH_RADIUS_M = 6_371_000.0
GRID_SIZE_DEG = 0.01  # ~1.1km grid cell size

def _to_grid_key(lat: float, lon: float) -> Tuple[int, int]:
    return (math.floor(lat / GRID_SIZE_DEG), math.floor(lon / GRID_SIZE_DEG))

class LocalSpatialIndex:
    """In-memory spatial hash grid for POI lookups."""
    
    def __init__(self):
        self._grid: Dict[Tuple[int, int], List[Place]] = {}

    def add(self, place: Place) -> None:
        key = _to_grid_key(place.lat, place.lon)
        if key not in self._grid:
            self._grid[key] = []
        self._grid[key].append(place)

    def _candidate_cells(self, south: float, west: float, north: float, east: float) -> Iterator[List[Place]]:
        min_lat, min_lon = _to_grid_key(south, west)
        max_lat, max_lon = _to_grid_key(north, east)
        cells = (max_lat - min_lat + 1) * (max_lon - min_lon + 1)
        if cells > len(self._grid):
            for (lat_key, lon_key), places in self._grid.items():
                if min_lat <= lat_key <= max_lat and min_lon <= lon_key <= max_lon:
                    yield places
        else:
            for lat_key in range(min_lat, max_lat + 1):
                for lon_key in range(min_lon, max_lon + 1):
                    places = self._grid.get((lat_key, lon_key))
                    if places is not None:
                        yield places

    def query_bbox(
        self,
        bounds: Tuple[float, float, float, float],
        tags: Optional[Dict[str, str]] = None,
    ) -> PlaceList:
        """Find indexed points inside inclusive (west, south, east, north) bounds."""
        west, south, east, north = bounds
        if not (-90 <= south <= north <= 90 and -180 <= west <= 180 and -180 <= east <= 180):
            raise ValueError("Invalid bounding box: expected (west, south, east, north) in degrees")

        if west > east:
            longitude_ranges = [(west, 180), (-180, east)]
        else:
            longitude_ranges = [(west, east)]
            # The dateline can be stored as either -180 or 180.
            if west == -180 and east < 180:
                longitude_ranges.append((180, 180))
            elif east == 180 and west > -180:
                longitude_ranges.append((-180, -180))

        results = PlaceList()
        for left, right in longitude_ranges:
            for place in chain.from_iterable(self._candidate_cells(south, left, north, right)):
                if not (south <= place.lat <= north and left <= place.lon <= right):
                    continue
                if tags and any(place.raw_tags.get(key) != value for key, value in tags.items()):
                    continue
                results.append(replace(place, raw_tags=place.raw_tags.copy()))
        return results

    def query_nearby(
        self, 
        center_lat: float, 
        center_lon: float, 
        radius_m: float, 
        category_name: Optional[str] = None,
        custom_tags: Optional[Dict[str, str]] = None
    ) -> PlaceList:
        
        if not (-90 <= center_lat <= 90 and -180 <= center_lon <= 180):
            raise ValueError("Query coordinates are out of range")
        if not math.isfinite(radius_m) or radius_m < 0:
            raise ValueError("Query radius must be finite and nonnegative")

        angle = radius_m / EARTH_RADIUS_M
        latitude = math.radians(center_lat)
        lat_delta = math.degrees(angle)
        south = max(-90, center_lat - lat_delta)
        north = min(90, center_lat + lat_delta)
        if south == -90 or north == 90:
            longitude_ranges = [(-180, 180)]
        else:
            lon_delta = math.degrees(math.asin(min(1.0, math.sin(angle) / math.cos(latitude))))
            west, east = center_lon - lon_delta, center_lon + lon_delta
            if west <= -180:
                longitude_ranges = [(west + 360, 180), (-180, east)]
            elif east >= 180:
                longitude_ranges = [(west, 180), (-180, east - 360)]
            else:
                longitude_ranges = [(west, east)]

        candidates = []
        for west, east in longitude_ranges:
            for places in self._candidate_cells(south, west, north, east):
                candidates.extend(places)

        results = PlaceList()
        for place in candidates:
            
            if category_name:
                matches_cat = (place.category == category_name or place.subtype == category_name)
                if not matches_cat and hasattr(place, "raw_tags") and place.raw_tags:
                    matches_cat = any(k == category_name or v == category_name for k, v in place.raw_tags.items())
                if not matches_cat:
                    continue

            
            if custom_tags:
                if not (hasattr(place, "raw_tags") and place.raw_tags):
                    continue
                if not all(place.raw_tags.get(k) == v for k, v in custom_tags.items()):
                    continue

            
            dist = self._haversine(center_lat, center_lon, place.lat, place.lon)
            if dist <= radius_m:
                
                result_place = replace(place, distance_m=round(dist), raw_tags=place.raw_tags.copy())
                results.append(result_place)

        results.sort(key=lambda p: p.distance_m)
        return results

    @staticmethod
    def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
        phi1, phi2 = math.radians(lat1), math.radians(lat2)
        delta_phi = math.radians(lat2 - lat1)
        delta_lambda = math.radians(math.remainder(lon2 - lon1, 360))
        a = math.sin(delta_phi / 2.0)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0)**2
        return EARTH_RADIUS_M * (2.0 * math.asin(math.sqrt(min(1.0, a))))
