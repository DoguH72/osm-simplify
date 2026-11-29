import os
import struct
import xml.etree.ElementTree as ET
import zlib
from itertools import accumulate

from osm_simplify.index import LocalSpatialIndex
from osm_simplify.models import Place

def _extract_subtype(tags: dict) -> str:
    for key in ["historic", "tourism", "leisure", "amenity", "man_made", "landuse"]:
        if key in tags:
            return tags[key]
    return "general"

def _map_category(tags: dict) -> str:
    amenity = tags.get("amenity", "")
    tourism = tags.get("tourism", "")
    historic = tags.get("historic", "")
    leisure = tags.get("leisure", "")
    landuse = tags.get("landuse", "")

    if amenity in {"restaurant", "cafe", "bar", "pub", "fast_food", "food_court", "ice_cream"}:
        return "food"
    if historic in {"monument", "memorial", "statue"} or tourism == "artwork" or tags.get("man_made") == "obelisk":
        return "monument"
    if leisure in {"park", "garden", "playground", "dog_park"} or landuse in {"recreation_ground", "village_green"}:
        return "park"

    return amenity or tourism or historic or leisure or "general"


MAX_HEADER_SIZE = 64 * 1024
MAX_BLOCK_SIZE = 32 * 1024 * 1024


def _varint(data, pos):
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            raise ValueError("Truncated PBF varint")
        byte = data[pos]
        pos += 1
        if shift == 63 and byte > 1:
            raise ValueError("PBF varint exceeds 64 bits")
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos


def _fields(data):
    pos = 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        field, wire = divmod(key, 8)
        if not 0 < field < 2**29:
            raise ValueError("Invalid PBF field number")
        if wire == 0:
            value, pos = _varint(data, pos)
        else:
            if wire == 2:
                length, pos = _varint(data, pos)
            elif wire in (1, 5):
                length = 8 if wire == 1 else 4
            else:
                raise ValueError(f"Unsupported PBF wire type: {wire}")
            end = pos + length
            if end > len(data):
                raise ValueError("Truncated PBF field")
            value, pos = data[pos:end], end
        yield field, wire, value


def _message(data, scalars=(), arrays=()):
    """Read selected numeric fields, including packed and unpacked arrays."""
    result = {field: [] for field in arrays}
    for field, wire, value in _fields(data):
        if field in scalars and wire == 0:
            result[field] = value
        elif field in arrays:
            if wire == 0:
                result[field].append(value)
            elif wire == 2:
                pos = 0
                while pos < len(value):
                    number, pos = _varint(value, pos)
                    result[field].append(number)
    if any(field not in result for field in scalars):
        raise ValueError("Missing required PBF primitive field")
    return result


def _zigzag(value):
    return (value >> 1) ^ -(value & 1)


def _signed(value):
    return value if value < 2**63 else value - 2**64


def _deltas(values):
    return accumulate(map(_zigzag, values))


def _string(strings, index):
    if index >= len(strings):
        raise ValueError("Invalid PBF string table index")
    return strings[index]


def _tags(strings, keys, values):
    if len(keys) != len(values):
        raise ValueError("Mismatched PBF tag columns")
    return {_string(strings, key): _string(strings, value)
            for key, value in zip(keys, values)}


def _coordinates(lat, lon, granularity, lat_offset, lon_offset):
    lat = (lat_offset + lat * granularity) / 1e9
    lon = (lon_offset + lon * granularity) / 1e9
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("PBF coordinates are out of range")
    return lat, lon


def _dense_nodes(data, strings, coordinate):
    fields = _message(data, arrays=(1, 8, 9, 10))
    ids, lats, lons, tags = (fields[field] for field in (1, 8, 9, 10))
    if len(ids) != len(lats) or len(ids) != len(lons):
        raise ValueError("Mismatched PBF dense node columns")
    values = iter(tags)
    for node_id, lat, lon in zip(_deltas(ids), _deltas(lats), _deltas(lons)):
        node_tags = {}
        if tags:
            key = next(values, None)
            while key:
                value = next(values, None)
                if value is None:
                    raise ValueError("Missing PBF dense tag value")
                node_tags[_string(strings, key)] = _string(strings, value)
                key = next(values, None)
            if key is None:
                raise ValueError("Missing PBF dense tag delimiter")
        yield 1, node_id, node_tags, coordinate(lat, lon)
    if next(values, None) is not None:
        raise ValueError("Extra PBF dense tags")


def _primitives(data):
    strings = None
    groups = []
    granularity, lat_offset, lon_offset = 100, 0, 0
    for field, wire, value in _fields(data):
        if field == 1 and wire == 2:
            strings = [entry.decode("utf-8") for key, kind, entry in _fields(value)
                       if key == 1 and kind == 2]
        elif field == 2 and wire == 2:
            groups.append(value)
        elif field == 17 and wire == 0:
            granularity = value
        elif field == 19 and wire == 0:
            lat_offset = _signed(value)
        elif field == 20 and wire == 0:
            lon_offset = _signed(value)
    if not strings or strings[0] or not 0 < granularity < 2**31:
        raise ValueError("Invalid PBF string table or granularity")

    def coordinate(lat, lon):
        return _coordinates(lat, lon, granularity, lat_offset, lon_offset)

    for group in groups:
        for kind, wire, value in _fields(group):
            if wire != 2:
                continue
            if kind == 2:
                yield from _dense_nodes(value, strings, coordinate)
            elif kind == 1:
                fields = _message(value, scalars=(1, 8, 9), arrays=(2, 3))
                tags = _tags(strings, fields[2], fields[3])
                yield kind, _zigzag(fields[1]), tags, coordinate(
                    _zigzag(fields[8]), _zigzag(fields[9]))
            elif kind == 3:
                fields = _message(value, scalars=(1,), arrays=(2, 3, 8, 9, 10))
                tags = _tags(strings, fields[2], fields[3])
                refs = list(_deltas(fields[8]))
                locations = None
                if fields[9] or fields[10]:
                    if len(refs) != len(fields[9]) or len(refs) != len(fields[10]):
                        raise ValueError("Mismatched PBF way location columns")
                    locations = [coordinate(lat, lon) for lat, lon in
                                 zip(_deltas(fields[9]), _deltas(fields[10]))]
                yield kind, _signed(fields[1]), tags, (refs, locations)
            elif kind == 4:
                fields = _message(value, scalars=(1,), arrays=(2, 3, 8, 9, 10))
                tags = _tags(strings, fields[2], fields[3])
                roles, refs, types = fields[8], fields[9], fields[10]
                if len(roles) != len(refs) or len(refs) != len(types):
                    raise ValueError("Mismatched PBF relation member columns")
                if any(member_type > 2 for member_type in types):
                    raise ValueError("Invalid PBF relation member type")
                for role in roles:
                    _string(strings, role)
                yield kind, _signed(fields[1]), tags, list(zip(types, _deltas(refs)))


def _read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("Truncated PBF file block")
    return data


def _blob(data):
    raw_size = None
    payloads = []
    for field, wire, value in _fields(data):
        if field == 2 and wire == 0:
            raw_size = value
        elif field in (1, 3, 4, 5, 6, 7) and wire == 2:
            payloads.append((field, value))
    if len(payloads) != 1:
        raise ValueError("Expected one PBF blob payload")
    field, payload = payloads[0]
    if field == 1:
        return payload
    if field != 3:
        raise ValueError(f"Unsupported PBF compression field: {field}")
    if raw_size is None or raw_size >= MAX_BLOCK_SIZE:
        raise ValueError("Invalid PBF decompressed size")
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(payload, raw_size + 1)
    except zlib.error as error:
        raise ValueError("Invalid PBF zlib data") from error
    if len(raw) != raw_size or not decoder.eof or decoder.unused_data:
        raise ValueError("PBF zlib data does not match its declared size")
    return raw


def _blocks(stream):
    while prefix := stream.read(4):
        if len(prefix) != 4:
            raise ValueError("Truncated PBF header length")
        size = struct.unpack(">I", prefix)[0]
        if not 0 < size < MAX_HEADER_SIZE:
            raise ValueError("Invalid PBF header size")
        header = {(field, wire): value for field, wire, value in
                  _fields(_read_exact(stream, size))}
        block_type = header.get((1, 2))
        blob_size = header.get((3, 0), 0)
        if not block_type or not 0 < blob_size < MAX_BLOCK_SIZE:
            raise ValueError("Invalid PBF blob header")
        blob = _read_exact(stream, blob_size)
        if block_type == b"OSMData":
            yield _blob(blob)
        elif block_type == b"OSMHeader":
            for field, wire, feature in _fields(_blob(blob)):
                if field == 4 and wire == 2 and feature not in (
                    b"OsmSchema-V0.6", b"DenseNodes"
                ):
                    raise ValueError(f"Unsupported required PBF feature: {feature!r}")


def _merge_bounds(bounds):
    result = None
    for south, west, north, east in bounds:
        if result is None:
            result = south, west, north, east
        else:
            result = (min(result[0], south), min(result[1], west),
                      max(result[2], north), max(result[3], east))
    return result


def _point_bounds(point):
    return (*point, *point)


def _way_center(bounds, locations):
    south, west, north, east = bounds
    longitude = (west + east) / 2
    if east - west > 180:
        
        largest_gap = west + 360 - east
        longitudes = sorted(lon for _, lon in locations)
        previous = longitudes[0]
        for current in longitudes:
            gap = current - previous
            if gap > largest_gap:
                largest_gap = gap
                longitude = (previous + current + 360) / 2
            previous = current
        if longitude > 180:
            longitude -= 360
    return (south + north) / 2, longitude


def _relation_bounds(relation_id, relations, nodes, ways):
    pending = [relation_id]
    visited = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        for kind, ref in relations.get(current, ()):
            if kind == 0 and ref in nodes:
                yield _point_bounds(nodes[ref])
            elif kind == 1 and ref in ways:
                yield ways[ref]
            elif kind == 2:
                pending.append(ref)


def _add_place(index, tags, point, osm_type, osm_id):
    subtype = _extract_subtype(tags)
    name = tags.get("name") or tags.get("brand") or tags.get("operator")
    index.add(Place(
        name=name or f"Unnamed {subtype.capitalize()}",
        category=_map_category(tags),
        subtype=subtype,
        lat=point[0],
        lon=point[1],
        distance_m=0,
        raw_tags=tags,
        osm_type=osm_type,
        osm_id=osm_id,
    ))


def _add_center(index, tags, bounds, osm_id):
    if tags and bounds is not None:
        south, west, north, east = bounds
        _add_place(index, tags, ((south + north) / 2, (west + east) / 2), "relation", osm_id)


class PBFReader:
    """Read snapshot PBF blocks and index tagged nodes, ways and relations."""

    def __init__(self, filepath: str):
        self.filepath = filepath

    def populate_index(self, index: LocalSpatialIndex) -> None:
        nodes, ways, relations, relation_tags = {}, {}, {}, {}
        with open(self.filepath, "rb") as stream:
            for block in _blocks(stream):
                for kind, osm_id, tags, geometry in _primitives(block):
                    if kind == 1:
                        nodes[osm_id] = geometry
                        if tags:
                            _add_place(index, tags, geometry, "node", osm_id)
                    elif kind == 3:
                        ways[osm_id] = tags, geometry
                    else:
                        relations[osm_id] = geometry
                        if tags:
                            relation_tags[osm_id] = tags

        way_bounds = {}
        while ways:
            osm_id, (tags, (refs, locations)) = ways.popitem()
            if locations is None:
                locations = (nodes[ref] for ref in refs if ref in nodes)
                if tags:
                    locations = list(locations)
            bounds = _merge_bounds(map(_point_bounds, locations))
            if bounds is not None:
                way_bounds[osm_id] = bounds
                if tags:
                    _add_place(index, tags, _way_center(bounds, locations), "way", osm_id)

        for osm_id, tags in relation_tags.items():
            bounds = _merge_bounds(_relation_bounds(osm_id, relations, nodes, way_bounds))
            _add_center(index, tags, bounds, osm_id)



def _xml_osm_id(element):
    try:
        return int(element.attrib.get("id"))
    except (TypeError, ValueError):
        return None


def load_local_file_to_index(filepath: str) -> LocalSpatialIndex:
    """Unified file loader. Automatically routes XML (.osm) or binary (.osm.pbf) to index."""
    filepath = os.fspath(filepath)
    suffix = os.path.splitext(filepath)[1].lower()
    index = LocalSpatialIndex()

    if suffix == ".pbf":
        pbf_reader = PBFReader(filepath)
        pbf_reader.populate_index(index)

    elif suffix == ".osm":
        tree = ET.parse(filepath)
        root = tree.getroot()
        node_coords = {}

        for node in root.findall("node"):
            node_coords[node.attrib['id']] = (float(node.attrib['lat']), float(node.attrib['lon']))

        for node in root.findall("node"):
            tags = {tag.attrib['k']: tag.attrib['v'] for tag in node.findall("tag")}
            if not tags:
                continue
            subtype = _extract_subtype(tags)
            name = tags.get("name") or tags.get("brand") or tags.get("operator") or f"Unnamed {subtype.capitalize()}"
            category = _map_category(tags)
            
            index.add(Place(
                name=name,
                category=category,
                subtype=subtype,
                lat=float(node.attrib['lat']),
                lon=float(node.attrib['lon']),
                distance_m=0,
                raw_tags=tags,
                osm_type="node",
                osm_id=_xml_osm_id(node),
            ))

        for way in root.findall("way"):
            tags = {tag.attrib['k']: tag.attrib['v'] for tag in way.findall("tag")}
            if not tags:
                continue
            lats, lons = [], []
            for nd in way.findall("nd"):
                ref = nd.attrib.get("ref")
                if ref in node_coords:
                    lats.append(node_coords[ref][0])
                    lons.append(node_coords[ref][1])
            if lats:
                subtype = _extract_subtype(tags)
                name = tags.get("name") or tags.get("brand") or f"Unnamed {subtype.capitalize()}"
                category = _map_category(tags)
                
                index.add(Place(
                    name=name,
                    category=category,
                    subtype=subtype,
                    lat=sum(lats) / len(lats),
                    lon=sum(lons) / len(lons),
                    distance_m=0,
                    raw_tags=tags,
                    osm_type="way",
                    osm_id=_xml_osm_id(way),
                ))

    else:
        raise ValueError(f"Unsupported OSM file extension: {suffix}")

    return index
