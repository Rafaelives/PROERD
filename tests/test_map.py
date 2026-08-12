import json
import re
import socket
import sys
import unittest
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import app
from proerd_data import create_record, get_db
from proerd_map import _load_json_asset, _municipality_rows, map_dashboard_data
from scripts.build_map_assets import geometry_contains_point


class MapDashboardTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        self.map_data_directory = PROJECT_ROOT / "map_data"
        self.spreadsheet_path = next(PROJECT_ROOT.glob("*proerd.xlsx"))
        app.config.update(
            TESTING=True,
            SECRET_KEY="test-secret-key",
            AUTH_USERNAME="admin",
            AUTH_PASSWORD="1234",
            SESSION_COOKIE_SECURE=False,
            CSRF_ENABLED=False,
            RECORDS_PER_PAGE=20,
            DATABASE_URL="",
            DATABASE=str(
                Path(self.temporary_directory.name) / "proerd-map-test.db"
            ),
            SOURCE_SPREADSHEET=str(self.spreadsheet_path),
            SOURCE_SHEET="localiz_instrut",
            MAP_DATA_DIR=str(self.map_data_directory),
        )
        _load_json_asset.cache_clear()
        self.client = app.test_client()

    def tearDown(self):
        _load_json_asset.cache_clear()
        self.temporary_directory.cleanup()

    def login(self):
        return self.client.post(
            "/login",
            data={"username": "admin", "password": "1234"},
        )

    def assert_layer_name(self, html, name, escaped_name):
        self.assertTrue(
            name in html or escaped_name in html,
            f"Camada {name!r} ausente no HTML do Folium.",
        )

    def test_map_routes_require_authentication(self):
        for path in ("/mapa", "/mapa/embed"):
            with self.subTest(path=path):
                response = self.client.get(path)

                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["Location"], "/login")

    def test_authenticated_map_page_exposes_iframe_kpis_and_methodology(self):
        self.login()

        response = self.client.get("/mapa")
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["Cache-Control"],
            "private, no-store",
        )
        self.assertRegex(
            html,
            r'<iframe\b[^>]*\bsrc="/mapa/embed"',
        )
        self.assertIn('sandbox="allow-scripts allow-popups"', html)
        expected_kpis = (
            ("Escolas consolidadas", "207"),
            ("Endereços mapeados", "221"),
            ("Alunos consolidados", "19.411"),
        )
        for label, value in expected_kpis:
            with self.subTest(kpi=label):
                self.assertRegex(
                    html,
                    rf"<small>{re.escape(label)}</small>\s*"
                    rf'<strong class="kpi-value">{re.escape(value)}</strong>',
                )
        self.assertRegex(
            html,
            r"221</strong>\s*"
            r'<span class="kpi-note">260 vínculos escola–instrutor</span>',
        )
        self.assertIn("Como interpretar os indicadores", html)
        self.assertIn("não são somados nessa aba", html)
        self.assertIn("não representa", html)
        self.assertIn("matrículas individualizadas em cada unidade", html)

    def test_map_embed_renders_complete_local_folium_layers_without_network(self):
        self.login()

        with (
            patch.object(
                socket,
                "create_connection",
                side_effect=AssertionError("O mapa não deve acessar a rede."),
            ),
            patch.object(
                urllib.request,
                "urlopen",
                side_effect=AssertionError("O mapa não deve acessar a rede."),
            ),
        ):
            response = self.client.get("/mapa/embed")

        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content_type.startswith("text/html"))
        self.assertEqual(
            response.headers["Cache-Control"],
            "private, no-store",
        )
        self.assertEqual(
            response.headers["Content-Security-Policy"],
            "sandbox allow-scripts allow-popups",
        )
        self.assertIn("leaflet", html.casefold())
        self.assertIn("L.geoJson", html)

        with (
            self.map_data_directory / "ceara_municipalities_ibge.geojson"
        ).open(encoding="utf-8") as source:
            boundaries = json.load(source)
        self.assertEqual(len(boundaries["features"]), 184)
        self.assertEqual(html.count('"name_key"'), 184)
        for municipality in ("Fortaleza", "Juazeiro do Norte", "Sobral"):
            with self.subTest(municipality=municipality):
                self.assertIn(municipality, html)

        self.assert_layer_name(
            html,
            "Municípios do Ceará",
            r"Munic\u00edpios do Cear\u00e1",
        )
        self.assert_layer_name(
            html,
            "Endereços geocodificados",
            r"Endere\u00e7os geocodificados",
        )
        self.assert_layer_name(
            html,
            "Endereços aproximados",
            r"Endere\u00e7os aproximados",
        )

        with (
            self.map_data_directory / "school_locations.json"
        ).open(encoding="utf-8") as source:
            school_asset = json.load(source)
        statuses = [
            school.get("geocode_status")
            for school in school_asset["schools"]
        ]
        self.assertEqual(len(statuses), 221)
        self.assertNotIn("precise", statuses)
        self.assertTrue(
            all(status in {"geocoded", "approximate"} for status in statuses)
        )
        self.assertGreater(statuses.count("geocoded"), 0)
        self.assertGreater(statuses.count("approximate"), 0)
        self.assertEqual(
            statuses.count("geocoded") + statuses.count("approximate"),
            221,
        )
        self.assertEqual(html.count("L.circleMarker("), 221)
        self.assertTrue(
            all("instructors" not in school for school in school_asset["schools"])
        )
        geometries = {
            feature["properties"]["name_key"]: feature["geometry"]
            for feature in boundaries["features"]
        }
        for school in school_asset["schools"]:
            with self.subTest(school=school["key"]):
                self.assertTrue(
                    geometry_contains_point(
                        geometries[school["municipality_key"]],
                        school["latitude"],
                        school["longitude"],
                    )
                )
        self.assertTrue(
            all(
                re.fullmatch(r"Instrutor \d{2}", item["label"])
                for item in school_asset["summary"][
                    "instructor_school_counts"
                ]
            )
        )

    def test_index_has_accessible_icon_only_link_to_map(self):
        self.login()

        response = self.client.get("/index")
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        link = re.search(
            r'(<a\b[^>]*class="map-forward-button"[^>]*>)(.*?)</a>',
            html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(link)
        opening_tag, body = link.groups()
        self.assertIn('href="/mapa"', opening_tag)
        self.assertRegex(opening_tag, r'aria-label="[^"]+"')
        self.assertIn('aria-hidden="true"', body)
        visible_text = re.sub(r"<[^>]+>", "", body).strip()
        self.assertEqual(visible_text, "")

    def test_map_dashboard_totals_do_not_duplicate_school_link_rows(self):
        self.login()

        with app.app_context():
            data = map_dashboard_data()
            database_students = get_db().execute(
                "SELECT COALESCE(SUM(total_students), 0) FROM proerd_records"
            ).fetchone()[0]

        stats = data["stats"]
        self.assertEqual(database_students, 19411)
        self.assertEqual(stats["total_students"], database_students)
        self.assertEqual(stats["current_students"], database_students)
        self.assertEqual(sum(item["value"] for item in data["segments"]), 19411)
        self.assertNotEqual(stats["total_students"], 61097)
        self.assertEqual(stats["consolidated_schools"], 207)
        self.assertEqual(stats["mapped_addresses"], 221)
        self.assertEqual(stats["school_links"], 260)
        self.assertEqual(stats["linked_instructors"], 63)

    def test_live_municipal_data_uses_normalized_names_without_changing_snapshot(self):
        self.login()

        with app.app_context():
            baseline_dashboard = map_dashboard_data()
            baseline_fortaleza = next(
                item
                for item in _municipality_rows()
                if item["key"] == "fortaleza"
            )
            instructor_name = get_db().execute(
                "SELECT instructor_name FROM proerd_records "
                "WHERE CASEFOLD(municipality) = CASEFOLD(?) LIMIT 1",
                ("Fortaleza",),
            ).fetchone()["instructor_name"]
            create_record(
                {
                    "post_grad": "SD",
                    "instructor_name": instructor_name.swapcase(),
                    "role": "INSTRUTOR",
                    "municipality": "  FORTALÉZA  ",
                    "crpm": "1º CRPM",
                    "ais": "AIS 1",
                    "year": 2026,
                    "schools": 1,
                    "classes_kids": 1,
                    "students_kids": 10,
                    "classes_fifth": 0,
                    "students_fifth": 0,
                    "classes_seventh": 0,
                    "students_seventh": 0,
                    "classes_high_school": 0,
                    "students_high_school": 0,
                }
            )

            fortaleza_rows = [
                item
                for item in _municipality_rows()
                if item["key"] == "fortaleza"
            ]
            updated_dashboard = map_dashboard_data()

        self.assertEqual(len(fortaleza_rows), 1)
        self.assertEqual(
            fortaleza_rows[0]["students"],
            baseline_fortaleza["students"] + 10,
        )
        self.assertEqual(
            fortaleza_rows[0]["school_links"],
            baseline_fortaleza["school_links"] + 1,
        )
        self.assertEqual(
            fortaleza_rows[0]["instructors"],
            baseline_fortaleza["instructors"],
        )
        self.assertEqual(
            updated_dashboard["stats"]["current_students"],
            baseline_dashboard["stats"]["current_students"] + 10,
        )
        self.assertEqual(
            updated_dashboard["stats"]["total_students"],
            baseline_dashboard["stats"]["total_students"],
        )


if __name__ == "__main__":
    unittest.main()
