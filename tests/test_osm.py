import importlib.util
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

from osm_simplify import Category, GeoFinder, LocalSpatialIndex, Place, PlaceList
from osm_simplify.pbf import load_local_file_to_index


def varint(value):
    value &= (1 << 64) - 1
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def zigzag(value):
    return (value << 1) ^ (value >> 63)


def scalar(field, value):
    return varint(field << 3) + varint(value)


def message(field, data):
    return varint((field << 3) | 2) + varint(len(data)) + data


def packed(field, *values):
    return message(field, b"".join(map(varint, values)))


def block(kind, payload, compressed=False):
    if compressed:
        blob = scalar(2, len(payload)) + message(3, zlib.compress(payload))
    else:
        blob = message(1, payload)
    header = message(1, kind) + scalar(3, len(blob))
    return struct.pack(">I", len(header)) + header + blob


def primitives(*groups):
    strings = b"".join(message(1, item.encode("utf-8")) for item in
                       ("", "name", "Cafe", "amenity", "cafe", "Park", "leisure",
                        "park", "Nested", "outer"))
    return (b"".join(message(2, group) for group in groups) + message(1, strings)
            + scalar(17, 1000) + scalar(19, -1000))


class PBFTests(unittest.TestCase):
    def read(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            filename = Path(tmp) / "extract.osm.pbf"
            filename.write_bytes(data)
            return load_local_file_to_index(filename)

    def test_forward_refs_dense_and_ordinary_nodes_nested_relation_and_cycles(self):
        named_park = packed(2, 1, 6) + packed(3, 5, 7)
        way = scalar(1, 8) + named_park + packed(8, zigzag(10), zigzag(-8), zigzag(97))
        
        parent = (scalar(1, 1) + packed(2, 1) + packed(3, 8) +
                  packed(8, 0) + packed(9, zigzag(2)) + packed(10, 2))
        child = (scalar(1, 2) + packed(8, 0, 9) +
                 packed(9, zigzag(1), zigzag(7)) + packed(10, 2, 1))
        dense = (packed(1, zigzag(2), zigzag(8)) + packed(8, zigzag(1), zigzag(4))
                 + packed(9, zigzag(0), zigzag(6)) + packed(10, 0, 0))
        node = (scalar(1, zigzag(3)) + scalar(2, 1) + packed(2, 3) +
                packed(3, 2, 4) + scalar(8, zigzag(1)) + scalar(9, 0))
        unresolved = scalar(1, 99) + named_park + packed(8, zigzag(999))
        data = (
            block(b"OSMHeader", message(4, b"OsmSchema-V0.6") + message(4, b"DenseNodes"))
            + block(b"Unrelated", b"ignored")
            + block(b"OSMData", primitives(message(4, parent) + message(4, child),
                                          message(3, way) + message(3, unresolved)))
            + block(b"OSMData", primitives(message(2, dense), message(1, node)), True)
        )
        index = self.read(data)
        places = {place.name: place for place in index.query_nearby(0, 0, 10)}
        self.assertEqual(set(places), {"Cafe", "Park", "Nested"})
        self.assertEqual(len(index.query_nearby(0, 0, 10)), 3)
        self.assertEqual(places["Cafe"].category, "food")
        self.assertEqual(places["Park"].raw_tags["leisure"], "park")
        self.assertEqual(
            [place.osm_id for place in index.query_bbox((0, 0, 0.00001, 0.00001), {"leisure": "park"})],
            [8],
        )
        for name, kind, osm_id in (("Cafe", "node", 3), ("Park", "way", 8),
                                   ("Nested", "relation", 1)):
            with self.subTest(name=name):
                place = places[name]
                self.assertEqual((place.osm_type, place.osm_id), (kind, osm_id))
                properties = place.to_geojson_feature()["properties"]
                self.assertEqual((properties["osm_type"], properties["osm_id"]), (kind, osm_id))
        for name in ("Park", "Nested"):
            self.assertAlmostEqual(places[name].lat, 0.000002)
            self.assertAlmostEqual(places[name].lon, 0.000003)

    def test_embedded_way_locations(self):
        way = scalar(1, 20) + packed(2, 1) + packed(3, 5) + packed(8, 2, 2)
        way += packed(9, 2, 4) + packed(10, 2, 4)
        index = self.read(block(b"OSMData", primitives(message(3, way))))
        place, = index.query_nearby(0, 0, 5)
        self.assertAlmostEqual(place.lat, 0.000001)
        self.assertAlmostEqual(place.lon, 0.000002)

    def test_way_center_crosses_antimeridian(self):
        
        east = (
            scalar(1, zigzag(1))
            + scalar(8, zigzag(1))
            + scalar(9, zigzag(179_999_000))
        )
        west = (
            scalar(1, zigzag(2))
            + scalar(8, zigzag(1))
            + scalar(9, zigzag(-179_999_000))
        )

        way = (
            scalar(1, 20)
            + packed(2, 1)
            + packed(3, 5)
            + packed(8, zigzag(1), zigzag(1))
        )
        header = block(b"OSMHeader", message(4, b"OsmSchema-V0.6"))
        data = block(
            b"OSMData",
            primitives(message(1, east) + message(1, west), message(3, way)),
        )
        index = self.read(header + data)

        for lon in (179.999, -179.999):
            with self.subTest(lon=lon):
                places = index.query_nearby(0, lon, 300)
                self.assertEqual([place.name for place in places], ["Park"])
                self.assertAlmostEqual(abs(places[0].lon), 180.0)

        self.assertEqual(index.query_nearby(0, 0, 300), [])

    def test_malformed_blocks_raise_value_error(self):
        bad_dense = packed(1, 2) + packed(8, 0) + packed(9, 0) + packed(10, 1)
        cases = [
            b"\0", struct.pack(">I", 65536), block(b"OSMData", b"\x80"),
            block(b"OSMData", b"\x0b"), block(b"OSMData", b"\x0a\x05"),
            block(b"OSMData", primitives(message(2, bad_dense))),
            block(b"OSMHeader", message(4, b"HistoricalInformation")),
            block(b"OSMData", b"")[:-1],
        ]
        for data in cases:
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.read(data)

    def test_zlib_size_mismatch(self):
        payload = scalar(2, 1) + message(3, zlib.compress(b"ab"))
        header = message(1, b"OSMData") + scalar(3, len(payload))
        with self.assertRaisesRegex(ValueError, "declared size"):
            self.read(struct.pack(">I", len(header)) + header + payload)


class LookupTests(unittest.TestCase):
    def test_places_in_bbox_filters_xml_viewport_and_reuses_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "viewport.osm"
            path.write_text(
                '<osm><node id="1" lat="45.07" lon="7.68">'
                '<tag k="tourism" v="museum"/><tag k="name" v="Museum"/></node>'
                '<node id="2" lat="45.071" lon="7.681"><tag k="tourism" v="gallery"/></node>'
                '<node id="3" lat="45.072" lon="7.687"><tag k="tourism" v="museum"/></node>'
                '<way id="1"><nd ref="1"/><nd ref="2"/>'
                '<tag k="tourism" v="museum"/><tag k="name" v="Museum Way"/></way></osm>',
                encoding="utf-8",
            )
            with patch.object(GeoFinder, "_file_index_cache", {}):
                finder = GeoFinder(0, 0, local_file=path)
                original_index = finder.spatial_index
                bounds = (7.68, 45.07, 7.685, 45.075)
                tags = {"tourism": "museum"}
                places = finder.places_in_bbox(bounds, tags=tags)
                self.assertIsInstance(places, PlaceList)
                self.assertCountEqual(
                    [(place.osm_type, place.osm_id) for place in places],
                    [("node", 1), ("way", 1)],
                )
                places[0].raw_tags.clear()
                self.assertEqual(len(finder.places_in_bbox(bounds, tags=tags)), 2)
                self.assertEqual(len(finder.places_in_bbox(bounds)), 3)
                self.assertIs(finder.spatial_index, original_index)

    def test_bbox_includes_upper_corner_and_returns_empty_place_list(self):
        index = LocalSpatialIndex()
        index.add(Place("Upper corner", "general", "general", 1, 2, 0))

        self.assertEqual([p.name for p in index.query_bbox((0, 0, 2, 1))], ["Upper corner"])
        empty = index.query_bbox((3, 3, 4, 4))
        self.assertIsInstance(empty, PlaceList)
        self.assertEqual(empty, [])

    def test_bbox_wraps_and_checks_exact_bounds(self):
        index = LocalSpatialIndex()
        points = (("East", 179.999), ("West", -179.999), ("Boundary", -180), ("Zero", 0),
                  ("Gap", 0.00015))
        for name, lon in points:
            index.add(Place(name, "general", "general", 0, lon, 0))
        self.assertCountEqual(
            [p.name for p in index.query_bbox((179.998, 0, -179.998, 0))],
            ["East", "West", "Boundary"],
        )
        self.assertEqual(
            [p.name for p in index.query_bbox((179.9995, 0, 180, 0))], ["Boundary"],
        )
        self.assertEqual(len(index.query_bbox((-180, -90, 180, 90))), 5)
        # The two ranges share a grid cell but exclude the gap inside it.
        self.assertCountEqual(
            [p.name for p in index.query_bbox((0.0002, 0, 0.0001, 0))],
            ["East", "West", "Boundary", "Zero"],
        )
        for bounds in ((0, 1, 1, 0), (-181, 0, 0, 1), (0, 0, float("nan"), 1)):
            with self.subTest(bounds=bounds), self.assertRaisesRegex(ValueError, "bounding box"):
                index.query_bbox(bounds)
        with self.assertRaisesRegex(ValueError, "local OSM file"):
            GeoFinder(0, 0).places_in_bbox((0, 0, 1, 1))

    def test_offline_filters_and_files_are_independent(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("first", "second"):
                (Path(tmp) / f"{name}.osm").write_text(
                    f'<osm><node id="1" lat="0" lon="0"><tag k="name" v="{name}"/>'
                    '<tag k="amenity" v="cafe"/></node></osm>', encoding="utf-8")
            with patch.object(GeoFinder, "_file_index_cache", {}):
                finder = GeoFinder(0, 0, local_file=Path(tmp) / "first.osm")
                places = finder.get_nearby(Category.FOOD, tags={"name": "first"})
                self.assertEqual(places[0].name, "first")
                self.assertEqual((places[0].osm_type, places[0].osm_id), ("node", 1))
                places[0].raw_tags.clear()
                self.assertEqual(finder.get_nearby(Category.FOOD, tags={"name": "second"}), [])
                self.assertEqual(len(finder.get_nearby(Category.FOOD, tags={"name": "first"})), 1)

                bounds = (-1, -1, 1, 1)
                place, = finder.places_in_bbox(bounds)
                self.assertEqual(place.name, "first")
                place.raw_tags.clear()
                nearby, = finder.get_nearby(Category.FOOD, tags={"name": "first"})
                self.assertEqual(nearby.raw_tags["amenity"], "cafe")

                finder.local_file = Path(tmp) / "second.osm"
                self.assertEqual([p.name for p in finder.places_in_bbox(bounds)], ["second"])
                self.assertEqual(finder.get_nearby(Category.FOOD)[0].name, "second")

    def test_online_zero_coordinates_and_tag_filters(self):
        response = Mock(status_code=200)
        response.json.return_value = {"elements": [
            {"type": "node", "id": 12, "lat": 0, "lon": 0, "tags": {"amenity": "cafe"}},
            {"lat": 0, "lon": 0, "tags": {"amenity": "pub"}},
        ]}
        with patch.object(GeoFinder, "_query_cache", {}), patch.object(
            GeoFinder, "_rate_limit_overpass"
        ), patch("osm_simplify.geo_finder.requests.post", return_value=response):
            finder = GeoFinder(0, 0)
            for subtype in ("cafe", "pub"):
                place, = finder.get_nearby(Category.FOOD, tags={"amenity": subtype})
                self.assertEqual((place.subtype, place.distance_m), (subtype, 0))
                identity = ("node", 12) if subtype == "cafe" else (None, None)
                self.assertEqual((place.osm_type, place.osm_id), identity)

    def test_wrapped_polar_and_large_searches(self):
        index = LocalSpatialIndex()
        index.add(Place("Date line", "general", "general", 0, -179.999, 0))
        index.add(Place("Polar", "general", "general", 89.999, -90, 0))
        self.assertEqual(index.query_nearby(0, 179.999, 300)[0].name, "Date line")
        self.assertEqual(index.query_nearby(90, 90, 200)[0].name, "Polar")
        self.assertEqual(len(index.query_nearby(0, 0, 21_000_000)), 2)


class NumPyTests(unittest.TestCase):
    def test_missing_numpy_reports_install_extra(self):
        with patch.dict("sys.modules", {"numpy": None}):
            with self.assertRaisesRegex(ImportError, r"osm-simplify\[numpy\]"):
                PlaceList().to_numpy()

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "requires numpy extra")
    def test_structured_export_and_empty_output(self):
        places = PlaceList([Place("Café", "food", "cafe", 0, 1.5, 42, {"name": "Café"})])
        array = places.to_numpy()
        self.assertEqual(array.shape, (1,))
        self.assertEqual(array["name"][0], "Café")
        self.assertEqual(array["distance_m"][0], 42)
        self.assertEqual(array["lon"][0], 1.5)
        self.assertEqual(array["lat"].dtype.kind, "f")
        array["raw_tags"][0].clear()
        self.assertEqual(places[0].raw_tags, {"name": "Café"})
        self.assertEqual(PlaceList().to_numpy().shape, (0,))
        self.assertEqual(PlaceList().to_numpy().dtype, array.dtype)
