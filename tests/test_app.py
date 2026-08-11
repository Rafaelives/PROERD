import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import app
from proerd_data import (
    _DatabaseConnection,
    create_record,
    get_db,
    init_db,
    update_record,
)


class AuthenticationAndCrudFlowTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        app.config.update(
            TESTING=True,
            SECRET_KEY="test-secret-key",
            AUTH_USERNAME="admin",
            AUTH_PASSWORD="1234",
            SESSION_COOKIE_SECURE=False,
            CSRF_ENABLED=False,
            RECORDS_PER_PAGE=20,
            DATABASE=str(
                Path(self.temporary_directory.name) / "proerd-test.db"
            ),
        )
        self.client = app.test_client()

    def tearDown(self):
        self.temporary_directory.cleanup()

    def login(self):
        return self.client.post(
            "/login",
            data={"username": "admin", "password": "1234"},
        )

    def record_data(self, **overrides):
        data = {
            "post_grad": "SD",
            "instructor_name": "Profissional de Teste",
            "role": "INSTRUTOR",
            "municipality": "MUNICÍPIO TESTE",
            "crpm": "9º CRPM",
            "ais": "AIS 99",
            "year": "2026",
            "schools": "2",
            "classes_kids": "1",
            "students_kids": "10",
            "classes_fifth": "2",
            "students_fifth": "20",
            "classes_seventh": "3",
            "students_seventh": "30",
            "classes_high_school": "4",
            "students_high_school": "40",
        }
        data.update(overrides)
        return data

    def database_value(self, query, parameters=()):
        with app.app_context():
            return get_db().execute(query, parameters).fetchone()[0]

    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")

    def test_index_requires_authentication(self):
        response = self.client.get("/index")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")

    def test_health_check_rejects_uninitialized_database(self):
        response = self.client.get("/healthz")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"status": "unavailable"})

    def test_health_check_confirms_database_is_ready(self):
        self.client.get("/login")

        response = self.client.get("/healthz")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "ok"})

    def test_login_page_has_complete_accessible_form(self):
        response = self.client.get("/login")
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('<h1 id="login-title">', html)
        self.assertIn('method="POST" action="/login"', html)
        self.assertIn('<label for="username">', html)
        self.assertIn('<label for="password">', html)
        self.assertRegex(
            html,
            r'id="username"\s+type="text"\s+name="username"',
        )
        self.assertRegex(
            html,
            r'id="password"\s+type="password"\s+name="password"',
        )
        self.assertIn('name="csrf_token"', html)
        self.assertIn('autocomplete="username"', html)
        self.assertIn('autocomplete="current-password"', html)
        self.assertGreaterEqual(html.count("required"), 2)
        self.assertRegex(
            html,
            r'class="password-toggle"\s+type="button"',
        )
        self.assertIn('aria-controls="password"', html)
        self.assertIn('aria-pressed="false"', html)
        self.assertRegex(
            html,
            r'class="submit-button"\s+type="submit"',
        )

    def test_valid_login_opens_dashboard_with_spreadsheet_data(self):
        response = self.login()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/index")

        dashboard = self.client.get("/index")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"Painel PROERD", dashboard.data)
        self.assertIn(b"19.411", dashboard.data)
        self.assertIn(b"Atendimentos por profissional", dashboard.data)

        with app.app_context():
            totals = get_db().execute(
                """
                SELECT
                    COUNT(*),
                    COUNT(DISTINCT instructor_name),
                    SUM(total_classes),
                    SUM(total_students)
                FROM proerd_records
                """
            ).fetchone()
        self.assertEqual(tuple(totals), (106, 70, 705, 19411))

    def test_spreadsheet_seed_is_idempotent(self):
        self.client.get("/login")

        with app.app_context():
            init_db()
            init_db()
            count = get_db().execute(
                "SELECT COUNT(*) FROM proerd_records"
            ).fetchone()[0]

        self.assertEqual(count, 106)

    def test_invalid_login_is_rejected(self):
        response = self.client.post(
            "/login",
            data={"username": "admin", "password": "senha-errada"},
        )

        self.assertEqual(response.status_code, 401)
        self.assertIn(b'value="admin"', response.data)
        self.assertNotIn(b"senha-errada", response.data)
        self.assertIn(b'role="alert"', response.data)
        self.assertIn(b"inv\xc3\xa1lidos", response.data)
        self.assertEqual(self.client.get("/index").status_code, 302)

    def test_empty_login_is_rejected(self):
        response = self.client.post("/login", data={})

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Preencha", response.data)
        self.assertEqual(self.client.get("/index").status_code, 302)

    def test_unicode_credentials_are_rejected_without_server_error(self):
        response = self.client.post(
            "/login",
            data={"username": "usuário", "password": "senhá"},
        )

        self.assertEqual(response.status_code, 401)

    def test_logout_clears_session(self):
        self.login()

        response = self.client.post("/logout")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")
        self.assertEqual(self.client.get("/index").status_code, 302)

    def test_anonymous_user_cannot_create_record(self):
        response = self.client.post("/records", data=self.record_data())

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")
        self.assertEqual(
            self.database_value("SELECT COUNT(*) FROM proerd_records"),
            106,
        )

    def test_create_record_recalculates_totals(self):
        self.login()

        response = self.client.post("/records", data=self.record_data())

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/index")
        with app.app_context():
            record = get_db().execute(
                """
                SELECT total_classes, total_students
                FROM proerd_records
                WHERE instructor_name = ?
                """,
                ("Profissional de Teste",),
            ).fetchone()
        self.assertIsNotNone(record)
        self.assertEqual(tuple(record), (10, 100))

    def test_data_layer_always_recalculates_forged_totals(self):
        self.login()
        data = self.record_data(
            instructor_name="Totais Protegidos",
            total_classes="999999",
            total_students="999999",
        )

        with app.app_context():
            record_id = create_record(data)
            created = get_db().execute(
                "SELECT total_classes, total_students FROM proerd_records WHERE id = ?",
                (record_id,),
            ).fetchone()
            self.assertEqual(tuple(created), (10, 100))

            data.update(
                classes_kids="2",
                students_kids="12",
                total_classes="1",
                total_students="1",
            )
            update_record(record_id, data)
            updated = get_db().execute(
                "SELECT total_classes, total_students FROM proerd_records WHERE id = ?",
                (record_id,),
            ).fetchone()

        self.assertEqual(tuple(updated), (11, 102))

    def test_invalid_record_is_not_created(self):
        self.login()
        before = self.database_value("SELECT COUNT(*) FROM proerd_records")

        response = self.client.post(
            "/records",
            data=self.record_data(students_kids="-1"),
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn("new=1", response.headers["Location"])
        self.assertEqual(
            self.database_value("SELECT COUNT(*) FROM proerd_records"),
            before,
        )

        invalid_year = self.client.post(
            "/records",
            data=self.record_data(year="0"),
        )
        self.assertEqual(invalid_year.status_code, 302)
        self.assertEqual(
            self.database_value("SELECT COUNT(*) FROM proerd_records"),
            before,
        )

    def test_update_record_changes_components_and_totals(self):
        self.login()
        with app.app_context():
            record_id = get_db().execute(
                "SELECT id FROM proerd_records ORDER BY id LIMIT 1"
            ).fetchone()[0]

        response = self.client.post(
            f"/records/{record_id}/update",
            data=self.record_data(
                instructor_name="Profissional Atualizado",
                students_kids="11",
                students_fifth="22",
                students_seventh="33",
                students_high_school="44",
            ),
        )

        self.assertEqual(response.status_code, 302)
        with app.app_context():
            record = get_db().execute(
                """
                SELECT instructor_name, total_classes, total_students
                FROM proerd_records WHERE id = ?
                """,
                (record_id,),
            ).fetchone()
        self.assertEqual(tuple(record), ("Profissional Atualizado", 10, 110))

    def test_update_record_persists_every_user_editable_column(self):
        self.login()
        with app.app_context():
            original = get_db().execute(
                """
                SELECT id, source_row, created_at
                FROM proerd_records ORDER BY id LIMIT 1
                """
            ).fetchone()

        data = self.record_data(
            post_grad="CAP TESTE",
            instructor_name="Profissional Completo",
            role="COORDENADOR TESTE",
            municipality="CIDADE COMPLETA",
            crpm="10º CRPM",
            ais="AIS 88",
            year="2031",
            schools="9",
            classes_kids="1",
            students_kids="11",
            classes_fifth="2",
            students_fifth="22",
            classes_seventh="3",
            students_seventh="33",
            classes_high_school="4",
            students_high_school="44",
        )
        data.update(total_classes="999", total_students="999")

        response = self.client.post(
            f"/records/{original['id']}/update",
            data=data,
        )

        self.assertEqual(response.status_code, 302)
        with app.app_context():
            updated = dict(
                get_db().execute(
                    "SELECT * FROM proerd_records WHERE id = ?",
                    (original["id"],),
                ).fetchone()
            )

        expected = {
            "post_grad": "CAP TESTE",
            "instructor_name": "Profissional Completo",
            "role": "COORDENADOR TESTE",
            "municipality": "CIDADE COMPLETA",
            "crpm": "10º CRPM",
            "ais": "AIS 88",
            "year": 2031,
            "schools": 9,
            "classes_kids": 1,
            "students_kids": 11,
            "classes_fifth": 2,
            "students_fifth": 22,
            "classes_seventh": 3,
            "students_seventh": 33,
            "classes_high_school": 4,
            "students_high_school": 44,
            "total_classes": 10,
            "total_students": 110,
        }
        for field, value in expected.items():
            self.assertEqual(updated[field], value, field)
        self.assertEqual(updated["source_row"], original["source_row"])
        self.assertEqual(updated["created_at"], original["created_at"])

    def test_delete_record_removes_it(self):
        self.login()
        with app.app_context():
            record_id = get_db().execute(
                "SELECT id FROM proerd_records ORDER BY id LIMIT 1"
            ).fetchone()[0]

        response = self.client.post(f"/records/{record_id}/delete")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            self.database_value(
                "SELECT COUNT(*) FROM proerd_records WHERE id = ?",
                (record_id,),
            ),
            0,
        )

    def test_filter_changes_dashboard_and_table(self):
        self.login()

        response = self.client.get(
            "/index",
            query_string={"municipality": "IGUATU"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"IGUATU", response.data)
        self.assertIn(b"6 registros", response.data)

    def test_multidimensional_filters_and_sorting(self):
        self.login()
        common = {
            "post_grad": "PG ESPECIAL",
            "role": "FUNCAO MULTIDIMENSIONAL",
            "municipality": "CIDADE MULTIDIMENSIONAL",
            "crpm": "10 CRPM",
            "ais": "AIS ESPECIAL",
            "year": "2030",
            "schools": "1",
            "classes_kids": "1",
            "classes_fifth": "0",
            "students_fifth": "0",
            "classes_seventh": "0",
            "students_seventh": "0",
            "classes_high_school": "0",
            "students_high_school": "0",
        }

        def add_record(name, **overrides):
            values = dict(common)
            values.update(instructor_name=name, students_kids="75")
            values.update(overrides)
            self.client.post("/records", data=self.record_data(**values))

        add_record("ALVO-MULTI Principal")
        add_record("ALVO-MULTI CRPM", crpm="11 CRPM")
        add_record("ALVO-MULTI Município", municipality="OUTRA CIDADE")
        add_record("ALVO-MULTI Ano", year="2029")
        add_record("ALVO-MULTI Função", role="OUTRA FUNCAO")
        add_record("ALVO-MULTI Posto", post_grad="OUTRO POSTO")
        add_record("ALVO-MULTI AIS", ais="OUTRA AIS")
        add_record(
            "ALVO-MULTI Etapa",
            classes_kids="0",
            students_kids="0",
            classes_fifth="1",
            students_fifth="75",
        )
        add_record("ALVO-MULTI Abaixo", students_kids="55")
        add_record("ALVO-MULTI Acima", students_kids="85")
        add_record("SEM MARCADOR")

        response = self.client.get(
            "/index",
            query_string={
                "q": "alvo-multi",
                "crpm": "10 CRPM",
                "municipality": "CIDADE MULTIDIMENSIONAL",
                "year": "2030",
                "role": "FUNCAO MULTIDIMENSIONAL",
                "post_grad": "PG ESPECIAL",
                "ais": "AIS ESPECIAL",
                "stage": "kids",
                "students_min": "60",
                "students_max": "80",
                "sort": "total_students",
                "order": "desc",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ALVO-MULTI Principal", response.data)
        for excluded in (
            b"ALVO-MULTI CRPM",
            b"ALVO-MULTI Munic",
            b"ALVO-MULTI Ano",
            b"ALVO-MULTI Fun",
            b"ALVO-MULTI Posto",
            b"ALVO-MULTI AIS",
            b"ALVO-MULTI Etapa",
            b"ALVO-MULTI Abaixo",
            b"ALVO-MULTI Acima",
            b"SEM MARCADOR",
        ):
            self.assertNotIn(excluded, response.data)
        self.assertIn(b"1 registros", response.data)

        sorted_response = self.client.get(
            "/index",
            query_string={
                "role": "FUNCAO MULTIDIMENSIONAL",
                "sort": "total_students",
                "order": "desc",
            },
        )
        self.assertLess(
            sorted_response.data.find(b"ALVO-MULTI Principal"),
            sorted_response.data.find(b"ALVO-MULTI Abaixo"),
        )

    def test_search_handles_unicode_and_literal_wildcards(self):
        self.login()
        self.client.post(
            "/records",
            data=self.record_data(
                instructor_name="COORDENAÇÃO 100%_REAL",
                role="COORDENAÇÃO ÁREA",
            ),
        )

        unicode_search = self.client.get(
            "/index",
            query_string={"q": "coordenação 100%_real"},
        )
        self.assertIn("COORDENAÇÃO 100%_REAL", unicode_search.get_data(as_text=True))

        exact_filter = self.client.get(
            "/index",
            query_string={"role": "coordenação área"},
        )
        self.assertIn("COORDENAÇÃO 100%_REAL", exact_filter.get_data(as_text=True))

        for wildcard in ("%", "_"):
            with self.subTest(wildcard=wildcard):
                response = self.client.get("/index", query_string={"q": wildcard})
                self.assertIn(b"1 registros", response.data)
                self.assertIn("COORDENAÇÃO 100%_REAL", response.get_data(as_text=True))

    def test_pagination_preserves_multidimensional_filters(self):
        self.login()
        app.config["RECORDS_PER_PAGE"] = 1
        for name, students in (("Paginação A", "10"), ("Paginação B", "20")):
            self.client.post(
                "/records",
                data=self.record_data(
                    instructor_name=name,
                    role="FUNCAO PAGINACAO",
                    classes_fifth="0",
                    students_fifth="0",
                    classes_seventh="0",
                    students_seventh="0",
                    classes_high_school="0",
                    students_high_school="0",
                    students_kids=students,
                ),
            )

        query = {
            "role": "FUNCAO PAGINACAO",
            "stage": "kids",
            "students_min": "0",
            "sort": "total_students",
            "order": "desc",
        }
        response = self.client.get("/index", query_string=query)
        html = response.get_data(as_text=True)

        self.assertIn("Próxima", html)
        self.assertIn("page=2", html)
        self.assertIn("role=FUNCAO+PAGINACAO", html)
        self.assertIn("stage=kids", html)
        self.assertIn("sort=total_students", html)

        second_page = self.client.get(
            "/index",
            query_string={**query, "page": "2"},
        )
        self.assertIn("Página 2 de 2", second_page.get_data(as_text=True))

    def test_dashboard_exposes_complete_column_and_detail_controls(self):
        self.login()
        with app.app_context():
            record_id = get_db().execute(
                "SELECT id FROM proerd_records ORDER BY id LIMIT 1"
            ).fetchone()[0]

        response = self.client.get("/index", query_string={"edit": record_id})

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Todas as colunas", response.data)
        self.assertIn(b"Expandir detalhes", response.data)
        self.assertIn(b"Linha de origem", response.data)
        for field in self.record_data():
            self.assertIn(f'name="{field}"'.encode(), response.data)

    def test_csrf_is_required_when_enabled(self):
        app.config["CSRF_ENABLED"] = True

        response = self.client.post(
            "/login",
            data={"username": "admin", "password": "1234"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Token CSRF ausente", response.data)

    def test_csrf_protects_every_authenticated_mutation(self):
        self.login()
        app.config["CSRF_ENABLED"] = True
        self.client.get("/index")
        with app.app_context():
            record_id = get_db().execute(
                "SELECT id FROM proerd_records ORDER BY id LIMIT 1"
            ).fetchone()[0]

        requests = (
            ("/records", self.record_data()),
            (f"/records/{record_id}/update", self.record_data()),
            (f"/records/{record_id}/delete", {}),
            ("/logout", {}),
        )
        for endpoint, data in requests:
            with self.subTest(endpoint=endpoint):
                response = self.client.post(endpoint, data=data)
                self.assertEqual(response.status_code, 400)
                self.assertIn(b"Token CSRF ausente", response.data)

    def test_unknown_route_returns_not_found(self):
        response = self.client.get("/rota-inexistente")

        self.assertEqual(response.status_code, 404)


class DatabaseBackendSelectionTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        self.database_path = str(
            Path(self.temporary_directory.name) / "backend-selection.db"
        )
        self.original_testing = app.config.get("TESTING")
        self.original_database = app.config.get("DATABASE")
        self.had_database_url = "DATABASE_URL" in app.config
        self.original_database_url = app.config.get("DATABASE_URL")

        app.config.update(
            TESTING=False,
            DATABASE=self.database_path,
        )
        app.config.pop("DATABASE_URL", None)

    def tearDown(self):
        app.config.update(
            TESTING=self.original_testing,
            DATABASE=self.original_database,
        )
        if self.had_database_url:
            app.config["DATABASE_URL"] = self.original_database_url
        else:
            app.config.pop("DATABASE_URL", None)
        self.temporary_directory.cleanup()

    def test_database_file_is_used_when_database_url_is_absent(self):
        raw_connection = Mock()
        fake_psycopg = Mock()

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DATABASE_URL", None)
            with patch.dict(sys.modules, {"psycopg": fake_psycopg}):
                with patch(
                    "proerd_data.sqlite3.connect",
                    return_value=raw_connection,
                ) as sqlite_connect:
                    with app.app_context():
                        database = get_db()

                        self.assertEqual(database.backend, "sqlite")
                        self.assertIs(get_db(), database)

        sqlite_connect.assert_called_once_with(Path(self.database_path))
        fake_psycopg.connect.assert_not_called()
        raw_connection.close.assert_called_once_with()

    def test_environment_database_url_selects_postgres_without_network(self):
        database_url = "postgresql://user:password@db.internal/proerd"
        raw_connection = Mock()
        fake_psycopg = Mock()
        fake_psycopg.connect.return_value = raw_connection

        with patch.dict(os.environ, {"DATABASE_URL": database_url}):
            with patch.dict(sys.modules, {"psycopg": fake_psycopg}):
                with patch("proerd_data.sqlite3.connect") as sqlite_connect:
                    with app.app_context():
                        database = get_db()

                        self.assertEqual(database.backend, "postgresql")
                        self.assertIs(get_db(), database)

        fake_psycopg.connect.assert_called_once_with(database_url)
        sqlite_connect.assert_not_called()
        raw_connection.close.assert_called_once_with()

    def test_configured_database_url_takes_precedence_over_environment(self):
        configured_url = "postgres://user:password@private-db/proerd"
        environment_url = "postgresql://other:secret@external-db/ignored"
        raw_connection = Mock()
        fake_psycopg = Mock()
        fake_psycopg.connect.return_value = raw_connection
        app.config["DATABASE_URL"] = configured_url

        with patch.dict(os.environ, {"DATABASE_URL": environment_url}):
            with patch.dict(sys.modules, {"psycopg": fake_psycopg}):
                with patch("proerd_data.sqlite3.connect") as sqlite_connect:
                    with app.app_context():
                        database = get_db()

                        self.assertTrue(database.is_postgres)

        fake_psycopg.connect.assert_called_once_with(configured_url)
        sqlite_connect.assert_not_called()
        raw_connection.close.assert_called_once_with()

    def test_postgres_query_without_parameters_omits_empty_parameter_tuple(self):
        raw_connection = Mock()
        raw_cursor = Mock()
        raw_cursor.description = None
        raw_connection.execute.return_value = raw_cursor
        database = _DatabaseConnection(raw_connection, "postgresql")
        query = "SELECT format('%I.%I', 'public', 'proerd_records')"

        database.execute(query)

        raw_connection.execute.assert_called_once_with(query)


if __name__ == "__main__":
    unittest.main()
