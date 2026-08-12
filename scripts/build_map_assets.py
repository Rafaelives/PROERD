#!/usr/bin/env python3
"""Gera os ativos versionados usados pelo mapa territorial do PROERD.

A geocodificacao e deliberadamente um passo de preparacao. A aplicacao web
nunca consulta o IBGE ou um geocodificador durante uma requisicao.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import ssl
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zipfile import ZipFile

import certifi


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from proerd_data import (  # noqa: E402
    _cell_value,
    _clean_person_name,
    _clean_text,
    _column_index,
    _shared_strings,
    _tag,
    _to_integer,
    _worksheet_path,
)


IBGE_GEOJSON_URL = (
    "https://servicodados.ibge.gov.br/api/v3/malhas/estados/23"
    "?formato=application/vnd.geo%2Bjson&qualidade=minima"
    "&intrarregiao=municipio"
)
IBGE_MUNICIPALITIES_URL = (
    "https://servicodados.ibge.gov.br/api/v1/localidades/estados/23/municipios"
)
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "PROERD-CE-map/1.0 (one-time school asset preparation)"
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
CEARA_BOUNDS = {
    "south": -7.95,
    "north": -2.45,
    "west": -41.55,
    "east": -37.00,
}
SCHOOL_RESULT_TYPES = {
    "school",
    "college",
    "kindergarten",
    "university",
    "training",
}
GENERIC_SCHOOL_TOKENS = {
    "a",
    "as",
    "b",
    "basica",
    "centro",
    "colegio",
    "creche",
    "da",
    "das",
    "de",
    "do",
    "dos",
    "eeb",
    "eef",
    "eeif",
    "eefti",
    "eemti",
    "educacao",
    "educacional",
    "estadual",
    "emeb",
    "emef",
    "emeif",
    "emti",
    "ensino",
    "escola",
    "fundamental",
    "infantil",
    "instituto",
    "integral",
    "municipal",
    "o",
    "os",
    "professor",
    "professora",
    "tempo",
}


def normalize_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", _clean_text(value)).casefold()
    without_marks = "".join(
        character
        for character in normalized
        if not unicodedata.combining(character)
    )
    return " ".join(re.findall(r"[a-z0-9]+", without_marks))


def read_json(path_or_url: str | Path):
    value = str(path_or_url)
    if value.startswith(("http://", "https://")):
        request = Request(value, headers={"User-Agent": USER_AGENT})
        with urlopen(request, timeout=60, context=SSL_CONTEXT) as response:
            return json.load(response)
    with Path(value).open(encoding="utf-8") as source:
        return json.load(source)


def worksheet_rows(spreadsheet: Path, sheet_name: str):
    with ZipFile(spreadsheet) as workbook:
        shared_strings = _shared_strings(workbook)
        worksheet = ElementTree.fromstring(
            workbook.read(_worksheet_path(workbook, sheet_name))
        )
        row_nodes = worksheet.findall(
            f".//{_tag('sheetData')}/{_tag('row')}"
        )
        for row_node in row_nodes:
            yield {
                _column_index(cell.attrib.get("r")): _clean_text(
                    _cell_value(cell, shared_strings)
                )
                for cell in row_node.findall(_tag("c"))
            }


def rows_as_dicts(spreadsheet: Path, sheet_name: str):
    rows = list(worksheet_rows(spreadsheet, sheet_name))
    if not rows:
        return []
    headers = {column: value for column, value in rows[0].items() if value}
    return [
        {headers[column]: value for column, value in row.items() if column in headers}
        for row in rows[1:]
    ]


def enrich_ibge_geojson(geojson, municipality_rows):
    names_by_code = {
        str(row["id"]): row["nome"]
        for row in municipality_rows
        if row.get("id") and row.get("nome")
    }
    missing_codes = []
    for feature in geojson.get("features", []):
        properties = feature.setdefault("properties", {})
        code = str(properties.get("codarea", ""))
        name = names_by_code.get(code)
        if name is None:
            missing_codes.append(code)
            continue
        properties["name"] = name
        properties["name_key"] = normalize_key(name)

    if missing_codes:
        raise ValueError(
            "Codigos da malha ausentes na API de Localidades: "
            + ", ".join(missing_codes)
        )
    if len(geojson.get("features", [])) != 184:
        raise ValueError("A malha do Ceara deve conter 184 municipios.")

    geojson["source"] = {
        "organization": "IBGE",
        "territory": "Malha Municipal do Ceara",
        "geometry_url": IBGE_GEOJSON_URL,
        "names_url": IBGE_MUNICIPALITIES_URL,
        "quality": "minima",
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
    }
    return geojson


def address_municipality(address: str) -> str:
    parts = [part.strip() for part in address.rsplit(",", 2)]
    if len(parts) == 3 and parts[-1].casefold() == "ce":
        return parts[-2]
    return ""


def load_school_groups(spreadsheet: Path, official_names):
    official_by_key = {normalize_key(name): name for name in official_names}
    groups = {}
    canonical_instructors = {}
    for row in rows_as_dicts(spreadsheet, "tabela_escolas_completa"):
        school = _clean_text(row.get("escola"))
        address = _clean_text(row.get("endereco"))
        instructor = _clean_person_name(row.get("nome"))
        if not school or not address:
            continue

        key = normalize_key(address)
        municipality_key = normalize_key(address_municipality(address))
        municipality = official_by_key.get(
            municipality_key,
            address_municipality(address).title(),
        )
        group = groups.setdefault(
            key,
            {
                "key": key,
                "school": school,
                "address": address,
                "municipality": municipality,
                "municipality_key": municipality_key,
                "instructors": set(),
            },
        )
        if instructor:
            instructor = canonical_instructors.setdefault(
                normalize_key(instructor),
                instructor,
            )
            group["instructors"].add(instructor)

    schools = []
    for group in groups.values():
        group["instructors"] = sorted(
            group["instructors"], key=lambda value: normalize_key(value)
        )
        group["instructor_count"] = len(group["instructors"])
        schools.append(group)
    return sorted(
        schools,
        key=lambda item: (
            item["municipality_key"],
            normalize_key(item["school"]),
        ),
    )


def load_consolidated_municipalities(spreadsheet: Path, official_names):
    official_by_key = {normalize_key(name): name for name in official_names}
    summaries = defaultdict(
        lambda: {"schools": 0, "students": 0, "crpms": set(), "ais": set()}
    )
    for row in rows_as_dicts(spreadsheet, "dados_gerais"):
        raw_name = _clean_text(row.get("Quantidade de Escolas por Município"))
        if not raw_name:
            continue
        key = normalize_key(raw_name)
        summary = summaries[key]
        summary["name"] = official_by_key.get(key, raw_name.title())
        summary["key"] = key
        summary["schools"] += _to_integer(row.get("ESCOLAS"))
        summary["students"] += _to_integer(row.get("qtd_alunos"))
        if _clean_text(row.get("CRPM")):
            summary["crpms"].add(_clean_text(row.get("CRPM")))
        if _clean_text(row.get("AIS")):
            summary["ais"].add(_clean_text(row.get("AIS")))

    result = []
    for summary in summaries.values():
        summary["crpms"] = sorted(summary["crpms"])
        summary["ais"] = sorted(summary["ais"])
        result.append(summary)
    return sorted(result, key=lambda item: item["key"])


def ring_centroid(ring):
    twice_area = 0.0
    x_total = 0.0
    y_total = 0.0
    for first, second in zip(ring, ring[1:] + ring[:1]):
        cross = first[0] * second[1] - second[0] * first[1]
        twice_area += cross
        x_total += (first[0] + second[0]) * cross
        y_total += (first[1] + second[1]) * cross
    if abs(twice_area) < 1e-12:
        return (
            sum(point[0] for point in ring) / len(ring),
            sum(point[1] for point in ring) / len(ring),
        )
    return (
        x_total / (3 * twice_area),
        y_total / (3 * twice_area),
    )


def ring_area(ring):
    return abs(
        sum(
            first[0] * second[1] - second[0] * first[1]
            for first, second in zip(ring, ring[1:] + ring[:1])
        )
    )


def point_in_ring(point, ring):
    longitude, latitude = point
    inside = False
    previous = ring[-1]
    for current in ring:
        x1, y1 = previous
        x2, y2 = current
        crosses = (y1 > latitude) != (y2 > latitude)
        if crosses:
            crossing_longitude = (
                (x2 - x1) * (latitude - y1) / (y2 - y1) + x1
            )
            if longitude < crossing_longitude:
                inside = not inside
        previous = current
    return inside


def point_in_polygon(point, polygon):
    return bool(
        polygon
        and point_in_ring(point, polygon[0])
        and not any(point_in_ring(point, hole) for hole in polygon[1:])
    )


def geometry_contains_point(geometry, latitude, longitude):
    polygons = (
        [geometry["coordinates"]]
        if geometry["type"] == "Polygon"
        else geometry["coordinates"]
    )
    return any(
        point_in_polygon((longitude, latitude), polygon)
        for polygon in polygons
    )


def point_segment_distance_squared(point, first, second):
    px, py = point
    x1, y1 = first
    x2, y2 = second
    dx = x2 - x1
    dy = y2 - y1
    if dx == 0 and dy == 0:
        return (px - x1) ** 2 + (py - y1) ** 2
    projection = ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)
    projection = min(1, max(0, projection))
    nearest_x = x1 + projection * dx
    nearest_y = y1 + projection * dy
    return (px - nearest_x) ** 2 + (py - nearest_y) ** 2


def representative_point(geometry):
    polygons = (
        [geometry["coordinates"]]
        if geometry["type"] == "Polygon"
        else geometry["coordinates"]
    )
    polygon = max(polygons, key=lambda item: ring_area(item[0]))
    outer_ring = polygon[0]
    minimum_x = min(point[0] for point in outer_ring)
    maximum_x = max(point[0] for point in outer_ring)
    minimum_y = min(point[1] for point in outer_ring)
    maximum_y = max(point[1] for point in outer_ring)

    candidates = [
        ring_centroid(outer_ring),
        ((minimum_x + maximum_x) / 2, (minimum_y + maximum_y) / 2),
        (
            sum(point[0] for point in outer_ring) / len(outer_ring),
            sum(point[1] for point in outer_ring) / len(outer_ring),
        ),
    ]
    grid_size = 25
    for x_index in range(grid_size):
        for y_index in range(grid_size):
            candidates.append(
                (
                    minimum_x
                    + (x_index + 0.5) * (maximum_x - minimum_x) / grid_size,
                    minimum_y
                    + (y_index + 0.5) * (maximum_y - minimum_y) / grid_size,
                )
            )

    inside_candidates = [
        point for point in candidates if point_in_polygon(point, polygon)
    ]
    if not inside_candidates:
        raise ValueError("Nao foi possivel encontrar ponto interior no municipio.")

    rings = [ring for ring in polygon if ring]
    best = max(
        inside_candidates,
        key=lambda point: min(
            point_segment_distance_squared(point, first, second)
            for ring in rings
            for first, second in zip(ring, ring[1:] + ring[:1])
        ),
    )
    return best[1], best[0]


def municipality_locations(geojson):
    locations = {}
    for feature in geojson["features"]:
        geometry = feature["geometry"]
        locations[feature["properties"]["name_key"]] = {
            "point": representative_point(geometry),
            "geometry": geometry,
        }
    return locations


def candidate_score(candidate, school, municipality):
    try:
        latitude = float(candidate["lat"])
        longitude = float(candidate["lon"])
    except (KeyError, TypeError, ValueError):
        return -1
    if not (
        CEARA_BOUNDS["south"] <= latitude <= CEARA_BOUNDS["north"]
        and CEARA_BOUNDS["west"] <= longitude <= CEARA_BOUNDS["east"]
    ):
        return -1

    result_type = normalize_key(candidate.get("type", ""))
    result_name = normalize_key(candidate.get("name", ""))
    display_name = normalize_key(candidate.get("display_name", ""))
    similarity = SequenceMatcher(
        None,
        normalize_key(school),
        result_name,
    ).ratio()
    score = similarity * 3
    if result_type in SCHOOL_RESULT_TYPES:
        score += 4
    if normalize_key(candidate.get("category", "")) == "amenity":
        score += 1
    if normalize_key(municipality) in display_name:
        score += 1
    return score


def result_is_plausible(school, result_name):
    display_name = normalize_key(result_name)
    returned_name = normalize_key(str(result_name).split(",", 1)[0])
    source_tokens = set(normalize_key(school["school"]).split())
    returned_tokens = set(returned_name.split())
    informative_tokens = source_tokens - GENERIC_SCHOOL_TOKENS
    returned_informative_tokens = returned_tokens - GENERIC_SCHOOL_TOKENS
    token_coverage = (
        len(informative_tokens & returned_tokens) / len(informative_tokens)
        if informative_tokens
        else 0
    )
    similarity = SequenceMatcher(
        None,
        normalize_key(school["school"]),
        returned_name,
    ).ratio()
    return (
        (
            similarity >= 0.72
            or (
                token_coverage == 1
                and not (
                    returned_informative_tokens - informative_tokens
                )
            )
        )
        and normalize_key(school["municipality"]) in display_name
    )


def geocode_school(school):
    parameters = {
        "q": f"{school['address']}, Brasil",
        "format": "jsonv2",
        "limit": 5,
        "countrycodes": "br",
        "viewbox": "-41.55,-2.45,-37.00,-7.95",
        "bounded": 1,
        "addressdetails": 1,
    }
    request = Request(
        f"{NOMINATIM_URL}?{urlencode(parameters)}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urlopen(request, timeout=45, context=SSL_CONTEXT) as response:
        candidates = json.load(response)

    ranked = sorted(
        (
            (candidate_score(candidate, school["school"], school["municipality"]), candidate)
            for candidate in candidates
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    if not ranked or ranked[0][0] < 5:
        return None
    score, candidate = ranked[0]
    if (
        normalize_key(candidate.get("type", "")) not in SCHOOL_RESULT_TYPES
        or not result_is_plausible(school, candidate.get("display_name", ""))
    ):
        return None
    return {
        "latitude": round(float(candidate["lat"]), 7),
        "longitude": round(float(candidate["lon"]), 7),
        "geocode_status": "geocoded",
        "geocode_provider": "Nominatim / OpenStreetMap",
        "geocode_score": round(score, 3),
        "geocode_result": candidate.get("display_name", ""),
        "geocode_attempted": True,
    }


def add_fallback_coordinates(schools, municipality_points):
    counters = Counter()
    for school in schools:
        if school.get("latitude") is not None:
            continue
        municipality_location = municipality_points.get(
            school["municipality_key"]
        )
        if municipality_location is None:
            school.update(
                geocode_status="unresolved",
                geocode_provider="",
            )
            continue

        index = counters[school["municipality_key"]]
        counters[school["municipality_key"]] += 1
        digest = int(hashlib.sha256(school["key"].encode()).hexdigest()[:8], 16)
        angle = index * 2.399963 + (digest % 360) * math.pi / 180
        radius = 0.0045 * (1 + math.sqrt(index))
        center_latitude, center_longitude = municipality_location["point"]
        latitude = center_latitude + math.sin(angle) * radius
        longitude = center_longitude + math.cos(angle) * radius
        for _attempt in range(20):
            if geometry_contains_point(
                municipality_location["geometry"], latitude, longitude
            ):
                break
            radius /= 2
            latitude = center_latitude + math.sin(angle) * radius
            longitude = center_longitude + math.cos(angle) * radius
        else:
            latitude = center_latitude
            longitude = center_longitude
        school.update(
            latitude=round(latitude, 7),
            longitude=round(longitude, 7),
            geocode_status="approximate",
            geocode_provider="Ponto interno da malha municipal do IBGE",
            geocode_score=0,
            geocode_result="",
        )


def school_records_for_asset(schools):
    return [
        {
            key: value
            for key, value in school.items()
            if key != "instructors"
        }
        for school in schools
    ]


def build_school_asset(
    spreadsheet,
    geojson,
    existing_asset=None,
    geocode=False,
    progress_callback=None,
):
    official_names = [
        feature["properties"]["name"] for feature in geojson["features"]
    ]
    schools = load_school_groups(spreadsheet, official_names)
    previous = {
        item["key"]: item
        for item in (existing_asset or {}).get("schools", [])
    }
    for school in schools:
        cached = previous.get(school["key"], {})
        if cached.get("geocode_attempted"):
            for field in (
                "latitude",
                "longitude",
                "geocode_status",
                "geocode_provider",
                "geocode_score",
                "geocode_result",
                "geocode_attempted",
            ):
                if field in cached:
                    school[field] = cached[field]
            status = school.get("geocode_status")
            if status in {"precise", "geocoded"}:
                if not result_is_plausible(
                    school,
                    school.get("geocode_result", ""),
                ):
                    school.pop("latitude", None)
                    school.pop("longitude", None)
                    school["geocode_status"] = "rejected"
                elif status == "precise":
                    school["geocode_status"] = "geocoded"
            else:
                # Pontos aproximados pertencem a uma versao especifica da
                # malha. Recalcula-os sempre para garantir que fiquem dentro
                # do poligono municipal atual.
                for field in (
                    "latitude",
                    "longitude",
                    "geocode_provider",
                    "geocode_score",
                    "geocode_result",
                ):
                    school.pop(field, None)
                school["geocode_status"] = "rejected"

    if geocode:
        pending = [
            school for school in schools if not school.get("geocode_attempted")
        ]
        for position, school in enumerate(pending, start=1):
            started = time.monotonic()
            try:
                result = geocode_school(school)
            except Exception as error:  # Continua e deixa o item retomavel.
                print(
                    f"[{position}/{len(pending)}] erro em {school['address']}: {error}",
                    flush=True,
                )
                elapsed = time.monotonic() - started
                time.sleep(max(0, 1.05 - elapsed))
                continue

            school["geocode_attempted"] = True
            if result:
                school.update(result)
                outcome = "geocodificado"
            else:
                outcome = "sem correspondencia"
            print(
                f"[{position}/{len(pending)}] {outcome}: {school['address']}",
                flush=True,
            )
            if progress_callback:
                progress_callback(schools)
            elapsed = time.monotonic() - started
            time.sleep(max(0, 1.05 - elapsed))

    add_fallback_coordinates(schools, municipality_locations(geojson))
    consolidated = load_consolidated_municipalities(
        spreadsheet,
        official_names,
    )
    mapped_by_municipality = defaultdict(
        lambda: {"addresses": 0, "links": 0, "instructors": set()}
    )
    for school in schools:
        mapped = mapped_by_municipality[school["municipality_key"]]
        mapped["addresses"] += 1
        mapped["links"] += school["instructor_count"]
        mapped["instructors"].update(school["instructors"])
    for municipality in consolidated:
        mapped = mapped_by_municipality.get(municipality["key"])
        municipality["mapped_addresses"] = (
            mapped["addresses"] if mapped else 0
        )
        municipality["school_links"] = mapped["links"] if mapped else 0
        municipality["linked_instructors"] = (
            len(mapped["instructors"]) if mapped else 0
        )
    linked_instructors = {
        instructor
        for school in schools
        for instructor in school["instructors"]
    }
    relationship_count = sum(
        school["instructor_count"] for school in schools
    )
    instructor_schools = defaultdict(set)
    for school in schools:
        for instructor in school["instructors"]:
            instructor_schools[normalize_key(instructor)].add(school["key"])
    instructor_school_counts = sorted(
        (len(addresses) for addresses in instructor_schools.values()),
        reverse=True,
    )
    return {
        "source": {
            "worksheet": "tabela_escolas_completa",
            "address_column": "endereco",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "geocoding": "Nominatim / OpenStreetMap with IBGE interior-point fallback",
        },
        "summary": {
            "mapped_addresses": len(schools),
            "school_links": relationship_count,
            "linked_instructors": len(linked_instructors),
            "instructor_school_counts": [
                {
                    "label": f"Instrutor {position:02d}",
                    "schools": count,
                }
                for position, count in enumerate(
                    instructor_school_counts,
                    start=1,
                )
            ],
            "consolidated_schools": sum(
                item["schools"] for item in consolidated
            ),
            "consolidated_students": sum(
                item["students"] for item in consolidated
            ),
        },
        "consolidated_municipalities": consolidated,
        "schools": school_records_for_asset(schools),
    }


def write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spreadsheet", type=Path)
    parser.add_argument("--ibge-geojson", default=IBGE_GEOJSON_URL)
    parser.add_argument(
        "--ibge-municipalities",
        default=IBGE_MUNICIPALITIES_URL,
    )
    parser.add_argument(
        "--output-directory",
        type=Path,
        default=PROJECT_ROOT / "map_data",
    )
    parser.add_argument(
        "--geocode",
        action="store_true",
        help="Consulta o Nominatim sequencialmente e grava o cache.",
    )
    args = parser.parse_args()

    spreadsheet = args.spreadsheet
    if spreadsheet is None:
        spreadsheet = next(
            PROJECT_ROOT.glob("*proerd.xlsx"),
            PROJECT_ROOT / "Relatório_proerd.xlsx",
        )
    if not spreadsheet.exists():
        raise SystemExit(f"Planilha nao encontrada: {spreadsheet}")

    geojson = enrich_ibge_geojson(
        read_json(args.ibge_geojson),
        read_json(args.ibge_municipalities),
    )
    geojson_path = args.output_directory / "ceara_municipalities_ibge.geojson"
    school_path = args.output_directory / "school_locations.json"
    progress_path = args.output_directory / "school_locations.progress.json"

    existing_asset = None
    if args.geocode and progress_path.exists():
        existing_asset = read_json(progress_path)
    elif school_path.exists():
        existing_asset = read_json(school_path)

    def persist_progress(partial_schools):
        partial_asset = {
            "source": {"partial": True},
            "schools": school_records_for_asset(partial_schools),
        }
        write_json(progress_path, partial_asset)

    school_asset = build_school_asset(
        spreadsheet,
        geojson,
        existing_asset=existing_asset,
        geocode=args.geocode,
        progress_callback=persist_progress,
    )
    # Publica os ativos somente depois que ambos foram gerados com sucesso.
    write_json(geojson_path, geojson)
    write_json(school_path, school_asset)
    progress_path.unlink(missing_ok=True)
    print(f"Malha: {geojson_path} ({len(geojson['features'])} municipios)")
    print(
        f"Escolas: {school_path} "
        f"({school_asset['summary']['mapped_addresses']} enderecos)"
    )


if __name__ == "__main__":
    main()
