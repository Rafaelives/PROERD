"""Dados e renderizacao do painel territorial do PROERD."""

from __future__ import annotations

import copy
import html
import json
import re
import unicodedata
from collections import Counter
from functools import lru_cache
from pathlib import Path

import folium
from branca.element import Element
from flask import current_app

from proerd_data import get_db


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_MAP_DATA_DIR = BASE_DIR / "map_data"
CEARA_BOUNDS = [[-7.95, -41.55], [-2.45, -37.00]]


def normalize_name(value):
    normalized = unicodedata.normalize("NFKD", str(value or "")).casefold()
    without_marks = "".join(
        character
        for character in normalized
        if not unicodedata.combining(character)
    )
    return " ".join(re.findall(r"[a-z0-9]+", without_marks))


def _data_directory():
    return Path(current_app.config.get("MAP_DATA_DIR", DEFAULT_MAP_DATA_DIR))


@lru_cache(maxsize=8)
def _load_json_asset(path_string, _modified_at=None):
    with Path(path_string).open(encoding="utf-8") as source:
        return json.load(source)


def _assets():
    data_directory = _data_directory()
    boundaries_path = data_directory / "ceara_municipalities_ibge.geojson"
    schools_path = data_directory / "school_locations.json"
    boundaries = _load_json_asset(
        str(boundaries_path), boundaries_path.stat().st_mtime_ns
    )
    schools = _load_json_asset(
        str(schools_path), schools_path.stat().st_mtime_ns
    )
    return boundaries, schools


def _municipality_rows():
    rows = get_db().execute(
        """
        SELECT
            municipality,
            instructor_name,
            schools,
            total_classes,
            total_students
        FROM proerd_records
        ORDER BY CASEFOLD(municipality)
        """
    ).fetchall()
    municipalities = {}
    for row in rows:
        key = normalize_name(row["municipality"])
        if not key:
            continue
        municipality = municipalities.setdefault(
            key,
            {
                "name": str(row["municipality"]).strip(),
                "key": key,
                "instructor_keys": set(),
                "school_links": 0,
                "classes": 0,
                "students": 0,
            },
        )
        instructor_key = normalize_name(row["instructor_name"])
        if instructor_key:
            municipality["instructor_keys"].add(instructor_key)
        municipality["school_links"] += int(row["schools"] or 0)
        municipality["classes"] += int(row["total_classes"] or 0)
        municipality["students"] += int(row["total_students"] or 0)

    result = []
    for municipality in municipalities.values():
        municipality["instructors"] = len(
            municipality.pop("instructor_keys")
        )
        result.append(municipality)
    return sorted(result, key=lambda item: item["key"])


def _stage_segments():
    totals = get_db().execute(
        """
        SELECT
            COALESCE(SUM(students_kids), 0) AS kids,
            COALESCE(SUM(students_fifth), 0) AS fifth,
            COALESCE(SUM(students_seventh), 0) AS seventh,
            COALESCE(SUM(students_high_school), 0) AS high_school
        FROM proerd_records
        """
    ).fetchone()
    stages = (
        ("Kids", "kids", "#b65034"),
        ("5º ano", "fifth", "#2e7766"),
        ("7º ano", "seventh", "#b77b19"),
        ("Ensino Médio", "high_school", "#3e739d"),
    )
    total = sum(int(totals[column] or 0) for _, column, _ in stages)
    return [
        {
            "label": label,
            "value": int(totals[column] or 0),
            "percentage": round(int(totals[column] or 0) * 100 / total, 1)
            if total
            else 0,
            "color": color,
        }
        for label, column, color in stages
    ]


def _decimal_br(value, digits=1):
    return f"{value:.{digits}f}".replace(".", ",")


def map_dashboard_data():
    _boundaries, school_asset = _assets()
    municipality_rows = _municipality_rows()
    summary = school_asset["summary"]
    schools = school_asset["schools"]
    consolidated_municipalities = school_asset.get(
        "consolidated_municipalities", []
    )

    current_students = sum(row["students"] for row in municipality_rows)
    instructor_rows = get_db().execute(
        "SELECT instructor_name FROM proerd_records"
    ).fetchall()
    instructors = len(
        {
            normalize_name(row["instructor_name"])
            for row in instructor_rows
            if normalize_name(row["instructor_name"])
        }
    )
    consolidated_schools = int(summary["consolidated_schools"])
    consolidated_students = int(summary["consolidated_students"])
    mapped_addresses = int(summary["mapped_addresses"])
    school_links = int(summary["school_links"])

    stats = {
        "served_municipalities": len(municipality_rows),
        "active_municipalities": sum(
            row["students"] > 0
            or row["classes"] > 0
            or row["school_links"] > 0
            for row in municipality_rows
        ),
        "consolidated_schools": consolidated_schools,
        "mapped_addresses": mapped_addresses,
        "school_links": school_links,
        "total_students": consolidated_students,
        "current_students": current_students,
        "instructors": int(instructors or 0),
        "linked_instructors": int(summary["linked_instructors"]),
        "students_per_school": _decimal_br(
            consolidated_students / consolidated_schools
            if consolidated_schools
            else 0
        ),
        "students_per_instructor": _decimal_br(
            current_students / instructors if instructors else 0
        ),
        "links_per_mapped_address": _decimal_br(
            school_links / mapped_addresses if mapped_addresses else 0,
            digits=2,
        ),
    }

    municipality_max = max(
        (item["students"] for item in consolidated_municipalities),
        default=1,
    )
    municipality_chart = []
    for item in sorted(
        consolidated_municipalities,
        key=lambda item: (-item["students"], item["key"]),
    )[:10]:
        schools_count = int(item.get("schools", 0))
        municipality_chart.append(
            {
                "label": item["name"],
                "students": int(item["students"]),
                "schools": schools_count,
                "instructors": int(item.get("linked_instructors", 0)),
                "students_per_school": _decimal_br(
                    item["students"] / schools_count if schools_count else 0
                ),
                "percentage": round(
                    item["students"] * 100 / municipality_max, 1
                ),
            }
        )

    top_instructors = summary.get("instructor_school_counts", [])[:10]
    instructor_max = max(
        (item["schools"] for item in top_instructors), default=1
    )
    instructor_chart = [
        {
            **item,
            "percentage": round(item["schools"] * 100 / instructor_max, 1),
        }
        for item in top_instructors
    ]

    distribution = Counter(school["instructor_count"] for school in schools)
    distribution_max = max(distribution.values(), default=1)
    instructor_distribution = [
        {
            "label": f"{count} instrutor" if count == 1 else f"{count} instrutores",
            "value": value,
            "percentage": round(value * 100 / distribution_max, 1),
        }
        for count, value in sorted(distribution.items())
    ]

    geocode_distribution = Counter(
        school.get("geocode_status", "unresolved") for school in schools
    )
    geocode_stats = {
        "geocoded": geocode_distribution["geocoded"],
        "approximate": geocode_distribution["approximate"],
        "total": sum(
            geocode_distribution[status]
            for status in ("geocoded", "approximate")
        ),
    }
    return {
        "stats": stats,
        "municipality_chart": municipality_chart,
        "instructor_chart": instructor_chart,
        "instructor_distribution": instructor_distribution,
        "segments": _stage_segments(),
        "geocode_stats": geocode_stats,
    }


def _fill_color(students, registered, active, maximum):
    if not registered:
        return "#e7ebe9"
    if not active:
        return "#ead9b6"
    ratio = students / maximum if maximum else 0
    if ratio >= 0.7:
        return "#8f3522"
    if ratio >= 0.4:
        return "#b65034"
    if ratio >= 0.2:
        return "#d77951"
    return "#edb08b"


def _enriched_boundaries(boundaries, municipality_rows, school_asset):
    enriched = copy.deepcopy(boundaries)
    rows_by_key = {row["key"]: row for row in municipality_rows}
    consolidated_by_key = {
        item["key"]: item
        for item in school_asset.get("consolidated_municipalities", [])
    }
    maximum = max(
        (row["students"] for row in municipality_rows), default=1
    )
    for feature in enriched["features"]:
        properties = feature["properties"]
        row = rows_by_key.get(properties["name_key"])
        consolidated = consolidated_by_key.get(properties["name_key"], {})
        registered = row is not None
        row = row or {
            "students": 0,
            "instructors": 0,
            "classes": 0,
            "school_links": 0,
        }
        active = bool(
            row["students"] or row["classes"] or row["school_links"]
        )
        properties.update(
            status=(
                "Com atividade"
                if active
                else "Cadastro sem atividade"
                if registered
                else "Sem registro"
            ),
            registered=registered,
            active=active,
            students=row["students"],
            schools=int(consolidated.get("schools", 0)),
            instructors=row["instructors"],
            classes=row["classes"],
            school_links=row["school_links"],
            fill_color=_fill_color(
                row["students"], registered, active, maximum
            ),
        )
    return enriched


def _school_popup(school):
    location_note = (
        "Correspondência localizada pelo endereço da planilha."
        if school.get("geocode_status") == "geocoded"
        else "Posição aproximada no município; confira antes de uso operacional."
    )
    return f"""
        <div style="font-family:Inter,system-ui,sans-serif;min-width:240px;color:#222d33">
            <strong style="display:block;color:#223442;font-size:14px;line-height:1.3">
                {html.escape(school['school'])}
            </strong>
            <span style="display:block;margin-top:5px;color:#5f6c72;font-size:12px">
                {html.escape(school['address'])}
            </span>
            <hr style="border:0;border-top:1px solid #e2e5e2;margin:10px 0">
            <div style="font-size:12px"><b>Município:</b> {html.escape(school['municipality'])}</div>
            <div style="font-size:12px;margin-top:4px"><b>Instrutores vinculados:</b> {school['instructor_count']}</div>
            <div style="margin-top:9px;color:#5f6c72;font-size:11px">{location_note}</div>
        </div>
    """


def build_folium_map():
    boundaries, school_asset = _assets()
    municipality_rows = _municipality_rows()
    enriched = _enriched_boundaries(
        boundaries,
        municipality_rows,
        school_asset,
    )

    map_object = folium.Map(
        location=[-5.25, -39.55],
        zoom_start=7,
        tiles=None,
        control_scale=True,
        prefer_canvas=True,
    )
    folium.TileLayer(
        tiles="CartoDB positron",
        name="Mapa claro",
        control=True,
        show=True,
    ).add_to(map_object)
    folium.TileLayer(
        tiles="OpenStreetMap",
        name="OpenStreetMap",
        control=True,
        show=False,
    ).add_to(map_object)

    tooltip = folium.GeoJsonTooltip(
        fields=(
            "name",
            "status",
            "students",
            "schools",
            "instructors",
            "classes",
            "school_links",
        ),
        aliases=(
            "Município:",
            "Situação:",
            "Alunos (registros atuais):",
            "Escolas (snapshot da planilha):",
            "Instrutores (registros atuais):",
            "Turmas (registros atuais):",
            "Vínculos (registros atuais):",
        ),
        localize=True,
        sticky=False,
        labels=True,
        style=(
            "background:#fff;border:1px solid #cbd2d1;border-radius:6px;"
            "box-shadow:0 6px 18px rgba(23,35,45,.16);color:#222d33;"
            "font-family:Inter,system-ui,sans-serif;font-size:12px;padding:9px"
        ),
    )
    popup = folium.GeoJsonPopup(
        fields=(
            "name",
            "status",
            "students",
            "schools",
            "instructors",
            "classes",
            "school_links",
        ),
        aliases=(
            "Município:",
            "Situação:",
            "Alunos (registros atuais):",
            "Escolas (snapshot da planilha):",
            "Instrutores (registros atuais):",
            "Turmas (registros atuais):",
            "Vínculos (registros atuais):",
        ),
        localize=True,
        labels=True,
    )
    folium.GeoJson(
        enriched,
        name="Municípios do Ceará",
        style_function=lambda feature: {
            "color": "#ffffff"
            if feature["properties"]["registered"]
            else "#7e8b8f",
            "weight": 1.2
            if feature["properties"]["registered"]
            else 0.65,
            "fillColor": feature["properties"]["fill_color"],
            "fillOpacity": 0.78
            if feature["properties"]["registered"]
            else 0.35,
        },
        highlight_function=lambda feature: {
            "color": "#17232d",
            "weight": 2.5,
            "fillOpacity": 0.9,
        },
        tooltip=tooltip,
        popup=popup,
        smooth_factor=1,
        zoom_on_click=False,
    ).add_to(map_object)

    geocoded_group = folium.FeatureGroup(
        name="Endereços geocodificados",
        show=True,
    ).add_to(map_object)
    approximate_group = folium.FeatureGroup(
        name="Endereços aproximados",
        show=False,
    ).add_to(map_object)
    for school in school_asset["schools"]:
        status = school.get("geocode_status")
        if status not in {"geocoded", "approximate"}:
            continue
        group = geocoded_group if status == "geocoded" else approximate_group
        color = "#2e7766" if status == "geocoded" else "#b77b19"
        tooltip_text = (
            f"{html.escape(school['school'])} · "
            f"{html.escape(school['municipality'])}"
        )
        folium.CircleMarker(
            location=[school["latitude"], school["longitude"]],
            radius=4.5 if status == "geocoded" else 3.8,
            color="#ffffff",
            weight=1.2,
            fill=True,
            fill_color=color,
            fill_opacity=0.92,
            tooltip=folium.Tooltip(tooltip_text, sticky=False),
            popup=folium.Popup(_school_popup(school), max_width=360),
        ).add_to(group)

    folium.LayerControl(collapsed=False, position="topright").add_to(map_object)
    map_object.fit_bounds(CEARA_BOUNDS, padding=(12, 12))
    map_object.get_root().header.add_child(
        Element(
            """
            <style>
                html, body { margin: 0; height: 100%; background: #f0f1ed; }
                .leaflet-container { font-family: Inter, system-ui, sans-serif; }
                .leaflet-control-layers { border: 0 !important; border-radius: 7px !important;
                    box-shadow: 0 5px 18px rgba(23,35,45,.18) !important; }
                .leaflet-popup-content { margin: 14px 16px; }
            </style>
            """
        )
    )
    return map_object.get_root().render()
