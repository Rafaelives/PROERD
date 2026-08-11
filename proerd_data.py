import os
import posixpath
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

from flask import current_app, g


MAIN_NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
RELATIONSHIP_NAMESPACE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
)

SOURCE_COLUMN_MAP = {
    "POST/GRAD": "post_grad",
    "NOME": "instructor_name",
    "FUNÇÃO": "role",
    "CIDADES ATENTIDAS": "municipality",
    "CRPM": "crpm",
    "AIS": "ais",
    "ANO": "year",
    "ESCOLAS": "schools",
    "TURMAS kids": "classes_kids",
    "Alunos kids": "students_kids",
    "Turmas 5º ano": "classes_fifth",
    "Alunos 5º ano": "students_fifth",
    "Turmas 7º ano": "classes_seventh",
    "Alunos 7º ano": "students_seventh",
    "Turmas Ens Méd": "classes_high_school",
    "Alunos Ens Méd": "students_high_school",
}

TEXT_FIELDS = (
    "post_grad",
    "instructor_name",
    "role",
    "municipality",
    "crpm",
    "ais",
)

NUMBER_FIELDS = (
    "year",
    "schools",
    "classes_kids",
    "students_kids",
    "classes_fifth",
    "students_fifth",
    "classes_seventh",
    "students_seventh",
    "classes_high_school",
    "students_high_school",
    "total_classes",
    "total_students",
)

EDITABLE_FIELDS = TEXT_FIELDS + NUMBER_FIELDS

CLASS_FIELDS = (
    "classes_kids",
    "classes_fifth",
    "classes_seventh",
    "classes_high_school",
)

STUDENT_FIELDS = (
    "students_kids",
    "students_fifth",
    "students_seventh",
    "students_high_school",
)

STAGE_FILTERS = {
    "kids": {
        "label": "Kids",
        "activity_clause": "(classes_kids > 0 OR students_kids > 0)",
    },
    "fifth": {
        "label": "5º ano",
        "activity_clause": "(classes_fifth > 0 OR students_fifth > 0)",
    },
    "seventh": {
        "label": "7º ano",
        "activity_clause": "(classes_seventh > 0 OR students_seventh > 0)",
    },
    "high_school": {
        "label": "Ensino Médio",
        "activity_clause": (
            "(classes_high_school > 0 OR students_high_school > 0)"
        ),
    },
}

SORT_OPTIONS = {
    "municipality": {
        "label": "Município",
        "expression": "CASEFOLD(municipality)",
    },
    "instructor_name": {
        "label": "Profissional",
        "expression": "CASEFOLD(instructor_name)",
    },
    "role": {
        "label": "Função",
        "expression": "CASEFOLD(role)",
    },
    "post_grad": {
        "label": "Posto/graduação",
        "expression": "CASEFOLD(post_grad)",
    },
    "crpm": {
        "label": "CRPM",
        "expression": "CASEFOLD(crpm)",
    },
    "ais": {
        "label": "AIS",
        "expression": "CASEFOLD(ais)",
    },
    "year": {"label": "Ano", "expression": "year"},
    "schools": {"label": "Escolas", "expression": "schools"},
    "total_classes": {
        "label": "Total de turmas",
        "expression": "total_classes",
    },
    "total_students": {
        "label": "Total de alunos",
        "expression": "total_students",
    },
    "id": {"label": "Código do registro", "expression": "id"},
}

SORT_DIRECTIONS = {
    "asc": "ASC",
    "desc": "DESC",
}

MAX_FILTER_INTEGER = 9_223_372_036_854_775_807

DATABASE_SCHEMA_TEMPLATE = """
CREATE TABLE IF NOT EXISTS proerd_records (
    id {id_definition},
    source_row INTEGER UNIQUE,
    post_grad TEXT NOT NULL,
    instructor_name TEXT NOT NULL,
    role TEXT NOT NULL,
    municipality TEXT NOT NULL,
    crpm TEXT NOT NULL,
    ais TEXT NOT NULL,
    year INTEGER NOT NULL CHECK (year BETWEEN 2000 AND 2100),
    schools INTEGER NOT NULL DEFAULT 0 CHECK (schools >= 0),
    classes_kids INTEGER NOT NULL DEFAULT 0 CHECK (classes_kids >= 0),
    students_kids INTEGER NOT NULL DEFAULT 0 CHECK (students_kids >= 0),
    classes_fifth INTEGER NOT NULL DEFAULT 0 CHECK (classes_fifth >= 0),
    students_fifth INTEGER NOT NULL DEFAULT 0 CHECK (students_fifth >= 0),
    classes_seventh INTEGER NOT NULL DEFAULT 0 CHECK (classes_seventh >= 0),
    students_seventh INTEGER NOT NULL DEFAULT 0 CHECK (students_seventh >= 0),
    classes_high_school INTEGER NOT NULL DEFAULT 0
        CHECK (classes_high_school >= 0),
    students_high_school INTEGER NOT NULL DEFAULT 0
        CHECK (students_high_school >= 0),
    total_classes INTEGER NOT NULL DEFAULT 0 CHECK (total_classes >= 0),
    total_students INTEGER NOT NULL DEFAULT 0 CHECK (total_students >= 0),
    created_at {timestamp_definition},
    updated_at {timestamp_definition}
);

CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_proerd_instructor
    ON proerd_records (instructor_name);
CREATE INDEX IF NOT EXISTS idx_proerd_municipality
    ON proerd_records (municipality);
CREATE INDEX IF NOT EXISTS idx_proerd_crpm
    ON proerd_records (crpm);
CREATE INDEX IF NOT EXISTS idx_proerd_ais
    ON proerd_records (ais);
"""

SQLITE_DATABASE_SCHEMA = DATABASE_SCHEMA_TEMPLATE.format(
    id_definition="INTEGER PRIMARY KEY AUTOINCREMENT",
    timestamp_definition="TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP",
)

POSTGRES_DATABASE_SCHEMA = DATABASE_SCHEMA_TEMPLATE.format(
    id_definition=(
        "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
    ),
    timestamp_definition="TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP",
)

POSTGRES_URL_PREFIXES = ("postgres://", "postgresql://")
POSTGRES_INIT_LOCK_KEYS = (1_884_726_337, 1_347_693_829)


def _tag(name):
    return f"{{{MAIN_NAMESPACE}}}{name}"


def _clean_text(value):
    if value is None:
        return ""
    return " ".join(str(value).replace("\xa0", " ").split())


def _clean_person_name(value):
    # A planilha possui uma ocorrência do mesmo nome com ponto final.
    return _clean_text(value).rstrip(".")


def _to_integer(value):
    if value in (None, ""):
        return 0
    try:
        return int(float(value))
    except (TypeError, ValueError) as error:
        raise ValueError(f"Valor numérico inválido na planilha: {value!r}") from error


def _column_index(reference):
    match = re.match(r"[A-Z]+", reference or "")
    if match is None:
        raise ValueError(f"Referência de célula inválida: {reference!r}")

    result = 0
    for character in match.group(0):
        result = result * 26 + ord(character) - ord("A") + 1
    return result - 1


def _shared_strings(workbook):
    try:
        root = ElementTree.fromstring(workbook.read("xl/sharedStrings.xml"))
    except KeyError:
        return []

    strings = []
    for item in root.findall(_tag("si")):
        text = "".join(node.text or "" for node in item.iter(_tag("t")))
        strings.append(text)
    return strings


def _cell_value(cell, shared_strings):
    value_node = cell.find(_tag("v"))
    raw_value = value_node.text if value_node is not None else ""
    cell_type = cell.attrib.get("t")

    if cell_type == "s" and raw_value != "":
        return shared_strings[int(raw_value)]
    if cell_type == "inlineStr":
        return "".join(node.text or "" for node in cell.iter(_tag("t")))
    if cell_type == "b":
        return raw_value == "1"
    return raw_value


def _worksheet_path(workbook, sheet_name):
    workbook_root = ElementTree.fromstring(workbook.read("xl/workbook.xml"))
    relationships_root = ElementTree.fromstring(
        workbook.read("xl/_rels/workbook.xml.rels")
    )
    targets = {
        relationship.attrib["Id"]: relationship.attrib["Target"]
        for relationship in relationships_root
    }

    sheets = workbook_root.find(_tag("sheets"))
    if sheets is None:
        raise ValueError("A planilha não possui uma lista de abas válida.")

    for sheet in sheets:
        if sheet.attrib.get("name") != sheet_name:
            continue
        relationship_id = sheet.attrib[
            f"{{{RELATIONSHIP_NAMESPACE}}}id"
        ]
        target = targets[relationship_id]
        if target.startswith("/"):
            return target.lstrip("/")
        return posixpath.normpath(posixpath.join("xl", target))

    raise ValueError(f"A aba {sheet_name!r} não foi encontrada na planilha.")


def load_spreadsheet_records(spreadsheet_path, sheet_name="localiz_instrut"):
    """Lê a aba consolidada da planilha XLSX usando apenas a biblioteca padrão."""
    spreadsheet_path = Path(spreadsheet_path)
    if not spreadsheet_path.exists():
        raise FileNotFoundError(
            f"Planilha de origem não encontrada: {spreadsheet_path}"
        )

    with ZipFile(spreadsheet_path) as workbook:
        shared_strings = _shared_strings(workbook)
        worksheet_path = _worksheet_path(workbook, sheet_name)
        worksheet = ElementTree.fromstring(workbook.read(worksheet_path))
        row_nodes = worksheet.findall(f".//{_tag('sheetData')}/{_tag('row')}")

        if not row_nodes:
            return []

        header_values = {}
        for cell in row_nodes[0].findall(_tag("c")):
            column = _column_index(cell.attrib.get("r"))
            header_values[column] = _clean_text(
                _cell_value(cell, shared_strings)
            )

        source_indexes = {}
        for column, header in header_values.items():
            field_name = SOURCE_COLUMN_MAP.get(header)
            if field_name:
                source_indexes[column] = field_name

        missing_columns = set(SOURCE_COLUMN_MAP.values()) - set(
            source_indexes.values()
        )
        if missing_columns:
            missing = ", ".join(sorted(missing_columns))
            raise ValueError(f"Colunas obrigatórias ausentes na planilha: {missing}")

        records = []
        canonical_names = {}
        for row_node in row_nodes[1:]:
            source_values = {}
            for cell in row_node.findall(_tag("c")):
                column = _column_index(cell.attrib.get("r"))
                field_name = source_indexes.get(column)
                if field_name:
                    source_values[field_name] = _cell_value(
                        cell,
                        shared_strings,
                    )

            instructor_name = _clean_person_name(
                source_values.get("instructor_name")
            )
            if not instructor_name:
                continue
            instructor_name = canonical_names.setdefault(
                instructor_name.casefold(),
                instructor_name,
            )

            record = {
                "source_row": int(row_node.attrib.get("r", 0)),
                "post_grad": _clean_text(source_values.get("post_grad")),
                "instructor_name": instructor_name,
                "role": _clean_text(source_values.get("role")),
                "municipality": _clean_text(source_values.get("municipality")),
                "crpm": _clean_text(source_values.get("crpm")),
                "ais": _clean_text(source_values.get("ais")),
                "year": _to_integer(source_values.get("year")),
                "schools": _to_integer(source_values.get("schools")),
                "classes_kids": _to_integer(source_values.get("classes_kids")),
                "students_kids": _to_integer(source_values.get("students_kids")),
                "classes_fifth": _to_integer(source_values.get("classes_fifth")),
                "students_fifth": _to_integer(source_values.get("students_fifth")),
                "classes_seventh": _to_integer(
                    source_values.get("classes_seventh")
                ),
                "students_seventh": _to_integer(
                    source_values.get("students_seventh")
                ),
                "classes_high_school": _to_integer(
                    source_values.get("classes_high_school")
                ),
                "students_high_school": _to_integer(
                    source_values.get("students_high_school")
                ),
            }
            record["total_classes"] = sum(
                record[field]
                for field in (
                    "classes_kids",
                    "classes_fifth",
                    "classes_seventh",
                    "classes_high_school",
                )
            )
            record["total_students"] = sum(
                record[field]
                for field in (
                    "students_kids",
                    "students_fifth",
                    "students_seventh",
                    "students_high_school",
                )
            )
            records.append(record)

    return records


def load_municipality_summary(spreadsheet_path, sheet_name="dados_gerais"):
    """Lê os totais municipais confiáveis usados como referência explicativa."""
    spreadsheet_path = Path(spreadsheet_path)
    with ZipFile(spreadsheet_path) as workbook:
        shared_strings = _shared_strings(workbook)
        worksheet_path = _worksheet_path(workbook, sheet_name)
        worksheet = ElementTree.fromstring(workbook.read(worksheet_path))
        row_nodes = worksheet.findall(f".//{_tag('sheetData')}/{_tag('row')}")
        if not row_nodes:
            return {"schools": 0, "students": 0, "municipalities": 0}

        headers = {}
        for cell in row_nodes[0].findall(_tag("c")):
            headers[_clean_text(_cell_value(cell, shared_strings))] = _column_index(
                cell.attrib.get("r")
            )

        required_headers = {
            "Quantidade de Escolas por Município",
            "ESCOLAS",
            "qtd_alunos",
        }
        if not required_headers.issubset(headers):
            missing = ", ".join(sorted(required_headers - set(headers)))
            raise ValueError(
                f"Colunas ausentes na aba de dados gerais: {missing}"
            )

        municipalities = set()
        schools = 0
        students = 0
        for row_node in row_nodes[1:]:
            values = {}
            for cell in row_node.findall(_tag("c")):
                values[_column_index(cell.attrib.get("r"))] = _cell_value(
                    cell,
                    shared_strings,
                )
            municipality = _clean_text(
                values.get(headers["Quantidade de Escolas por Município"])
            )
            if not municipality:
                continue
            municipalities.add(municipality.casefold())
            schools += _to_integer(values.get(headers["ESCOLAS"]))
            students += _to_integer(values.get(headers["qtd_alunos"]))

    return {
        "schools": schools,
        "students": students,
        "municipalities": len(municipalities),
    }


class _PostgresRow:
    """Expõe uma linha do psycopg como sqlite3.Row para o restante do app."""

    __slots__ = ("_columns", "_indexes", "_values")

    def __init__(self, columns, values):
        self._columns = tuple(columns)
        self._indexes = {
            column: index for index, column in enumerate(self._columns)
        }
        self._values = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, str):
            key = self._indexes[key]
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def keys(self):
        return list(self._columns)


class _PostgresCursor:
    def __init__(self, cursor):
        self._cursor = cursor
        self._columns = tuple(
            column.name if hasattr(column, "name") else column[0]
            for column in (cursor.description or ())
        )

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def _row(self, values):
        if values is None:
            return None
        return _PostgresRow(self._columns, values)

    def fetchone(self):
        return self._row(self._cursor.fetchone())

    def fetchall(self):
        return [self._row(values) for values in self._cursor.fetchall()]

    def __iter__(self):
        for values in self._cursor:
            yield self._row(values)


class _DatabaseConnection:
    """Pequena camada DB-API que mantém o SQL atual nos dois bancos."""

    def __init__(self, connection, backend):
        self._connection = connection
        self.backend = backend

    @property
    def is_postgres(self):
        return self.backend == "postgresql"

    def _query(self, query):
        if not self.is_postgres:
            return query
        return query.replace("CASEFOLD(", "LOWER(").replace("?", "%s")

    def execute(self, query, parameters=None):
        adapted_query = self._query(query)
        if parameters is None:
            cursor = self._connection.execute(adapted_query)
        else:
            cursor = self._connection.execute(adapted_query, parameters)
        if self.is_postgres:
            return _PostgresCursor(cursor)
        return cursor

    def executemany(self, query, parameter_rows):
        if not self.is_postgres:
            return self._connection.executemany(query, parameter_rows)

        cursor = self._connection.cursor()
        cursor.executemany(self._query(query), parameter_rows)
        return _PostgresCursor(cursor)

    def executescript(self, script):
        if not self.is_postgres:
            return self._connection.executescript(script)

        cursor = self._connection.cursor()
        for statement in script.split(";"):
            statement = statement.strip()
            if statement:
                cursor.execute(statement)
        return _PostgresCursor(cursor)

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()


def _database_target():
    # Os testes atuais configuram DATABASE com um arquivo SQLite temporário.
    if current_app.config.get("TESTING"):
        return str(current_app.config["DATABASE"])

    return str(
        current_app.config.get("DATABASE_URL")
        or os.getenv("DATABASE_URL")
        or current_app.config["DATABASE"]
    )


def _connect_database(target):
    if target.startswith(POSTGRES_URL_PREFIXES):
        try:
            import psycopg
        except ImportError as error:
            raise RuntimeError(
                "A URL aponta para PostgreSQL, mas o pacote psycopg não está "
                "instalado. Adicione 'psycopg[binary]' aos requisitos."
            ) from error
        return _DatabaseConnection(psycopg.connect(target), "postgresql")

    database_path = Path(target)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    connection.create_function(
        "CASEFOLD",
        1,
        lambda value: str(value or "").casefold(),
        deterministic=True,
    )
    connection.execute("PRAGMA foreign_keys = ON")
    return _DatabaseConnection(connection, "sqlite")


def get_db():
    if "database" not in g:
        g.database = _connect_database(_database_target())
    return g.database


def close_db(_error=None):
    database = g.pop("database", None)
    if database is not None:
        database.close()


def _spreadsheet_seed():
    records = load_spreadsheet_records(
        current_app.config["SOURCE_SPREADSHEET"],
        current_app.config.get("SOURCE_SHEET", "localiz_instrut"),
    )
    municipality_summary = load_municipality_summary(
        current_app.config["SOURCE_SPREADSHEET"]
    )
    spreadsheet_name = Path(current_app.config["SOURCE_SPREADSHEET"]).name

    metadata = {
        "spreadsheet_imported_at": datetime.now(timezone.utc).isoformat(),
        "spreadsheet_source": spreadsheet_name,
        "spreadsheet_sheet": current_app.config.get(
            "SOURCE_SHEET",
            "localiz_instrut",
        ),
        "spreadsheet_records": str(len(records)),
        "spreadsheet_unique_schools": str(municipality_summary["schools"]),
        "spreadsheet_served_municipalities": str(
            municipality_summary["municipalities"]
        ),
        "spreadsheet_summary_students": str(municipality_summary["students"]),
    }
    return records, metadata


def _insert_spreadsheet_seed(database, records, metadata):
    columns = ("source_row",) + EDITABLE_FIELDS
    placeholders = ", ".join("?" for _column in columns)
    column_list = ", ".join(columns)
    database.executemany(
        f"INSERT INTO proerd_records ({column_list}) VALUES ({placeholders})",
        [tuple(record[column] for column in columns) for record in records],
    )
    database.executemany(
        "INSERT INTO app_meta (key, value) VALUES (?, ?)",
        metadata.items(),
    )


def _init_sqlite(database):
    database.executescript(SQLITE_DATABASE_SCHEMA)

    imported = database.execute(
        "SELECT value FROM app_meta WHERE key = 'spreadsheet_imported_at'"
    ).fetchone()
    if imported is not None:
        return

    records, metadata = _spreadsheet_seed()

    try:
        database.execute("BEGIN IMMEDIATE")
        imported = database.execute(
            "SELECT value FROM app_meta WHERE key = 'spreadsheet_imported_at'"
        ).fetchone()
        if imported is None:
            _insert_spreadsheet_seed(database, records, metadata)
        database.commit()
    except Exception:
        database.rollback()
        raise


def _init_postgres(database):
    # Caminho comum: evita lock global e DDL repetida em toda requisição.
    try:
        relations = database.execute(
            """
            SELECT
                to_regclass('proerd_records') AS records_table,
                to_regclass('app_meta') AS meta_table,
                to_regclass('idx_proerd_instructor') AS instructor_index,
                to_regclass('idx_proerd_municipality') AS municipality_index,
                to_regclass('idx_proerd_crpm') AS crpm_index,
                to_regclass('idx_proerd_ais') AS ais_index
            """
        ).fetchone()
        schema_exists = all(value is not None for value in relations)
        if schema_exists:
            imported = database.execute(
                "SELECT value FROM app_meta "
                "WHERE key = 'spreadsheet_imported_at'"
            ).fetchone()
            if imported is not None:
                database.commit()
                return
        database.rollback()
    except Exception:
        database.rollback()
        raise

    # O lock transacional cobre apenas a criação/reparo e o primeiro seed.
    try:
        database.execute(
            "SELECT pg_advisory_xact_lock(?, ?)",
            POSTGRES_INIT_LOCK_KEYS,
        )
        database.executescript(POSTGRES_DATABASE_SCHEMA)
        imported = database.execute(
            "SELECT value FROM app_meta WHERE key = 'spreadsheet_imported_at'"
        ).fetchone()
        if imported is None:
            records, metadata = _spreadsheet_seed()
            _insert_spreadsheet_seed(database, records, metadata)
        database.commit()
    except Exception:
        database.rollback()
        raise


def init_db():
    """Cria o banco configurado e importa a planilha uma única vez."""
    database = get_db()
    if database.is_postgres:
        _init_postgres(database)
    else:
        _init_sqlite(database)


def _text_arg(args, name):
    value = args.get(name)
    if value is None:
        return ""
    return str(value).strip()


def _integer_arg(args, name, minimum=None, maximum=None):
    raw_value = _text_arg(args, name)
    if not raw_value:
        return None
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return None
    if minimum is not None and value < minimum:
        return None
    if maximum is not None and value > maximum:
        return None
    return value


def _escape_like(value):
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _filters_from_args(args):
    stage = _text_arg(args, "stage").lower()
    if stage not in STAGE_FILTERS:
        stage = ""

    sort = _text_arg(args, "sort").lower()
    if sort not in SORT_OPTIONS:
        sort = "municipality"

    order = _text_arg(args, "order").lower()
    if order not in SORT_DIRECTIONS:
        order = "asc"

    students_min = _integer_arg(
        args,
        "students_min",
        minimum=0,
        maximum=MAX_FILTER_INTEGER,
    )
    students_max = _integer_arg(
        args,
        "students_max",
        minimum=0,
        maximum=MAX_FILTER_INTEGER,
    )
    if (
        students_min is not None
        and students_max is not None
        and students_min > students_max
    ):
        students_min, students_max = students_max, students_min

    return {
        "q": _text_arg(args, "q"),
        "crpm": _text_arg(args, "crpm"),
        "municipality": _text_arg(args, "municipality"),
        "year": _integer_arg(args, "year", minimum=2000, maximum=2100),
        "role": _text_arg(args, "role"),
        "post_grad": _text_arg(args, "post_grad"),
        "ais": _text_arg(args, "ais"),
        "students_min": students_min,
        "students_max": students_max,
        "stage": stage,
        "sort": sort,
        "order": order,
    }


def _where_clause(filters):
    conditions = []
    parameters = []

    if filters["q"]:
        search = f"%{_escape_like(filters['q'])}%"
        conditions.append(
            "(CASEFOLD(instructor_name) LIKE CASEFOLD(?) ESCAPE '!' "
            "OR CASEFOLD(role) LIKE CASEFOLD(?) ESCAPE '!' "
            "OR CASEFOLD(municipality) LIKE CASEFOLD(?) ESCAPE '!' "
            "OR CASEFOLD(ais) LIKE CASEFOLD(?) ESCAPE '!')"
        )
        parameters.extend([search, search, search, search])
    if filters["crpm"]:
        conditions.append("CASEFOLD(crpm) = CASEFOLD(?)")
        parameters.append(filters["crpm"])
    if filters["municipality"]:
        conditions.append("CASEFOLD(municipality) = CASEFOLD(?)")
        parameters.append(filters["municipality"])
    if filters["year"] is not None:
        conditions.append("year = ?")
        parameters.append(filters["year"])
    if filters["role"]:
        conditions.append("CASEFOLD(role) = CASEFOLD(?)")
        parameters.append(filters["role"])
    if filters["post_grad"]:
        conditions.append("CASEFOLD(post_grad) = CASEFOLD(?)")
        parameters.append(filters["post_grad"])
    if filters["ais"]:
        conditions.append("CASEFOLD(ais) = CASEFOLD(?)")
        parameters.append(filters["ais"])
    if filters["students_min"] is not None:
        conditions.append("total_students >= ?")
        parameters.append(filters["students_min"])
    if filters["students_max"] is not None:
        conditions.append("total_students <= ?")
        parameters.append(filters["students_max"])
    if filters["stage"]:
        conditions.append(STAGE_FILTERS[filters["stage"]]["activity_clause"])

    if not conditions:
        return "", parameters
    return " WHERE " + " AND ".join(conditions), parameters


def dashboard_data(args, per_page=20):
    database = get_db()
    filters = _filters_from_args(args)
    where_clause, parameters = _where_clause(filters)
    sort_expression = SORT_OPTIONS[filters["sort"]]["expression"]
    sort_direction = SORT_DIRECTIONS[filters["order"]]

    stats = database.execute(
        f"""
        SELECT
            COUNT(*) AS record_count,
            COUNT(DISTINCT instructor_name) AS instructors,
            COUNT(DISTINCT municipality) AS municipalities,
            COALESCE(SUM(schools), 0) AS schools,
            COALESCE(SUM(total_classes), 0) AS total_classes,
            COALESCE(SUM(total_students), 0) AS total_students
        FROM proerd_records
        {where_clause}
        """,
        parameters,
    ).fetchone()

    total_records = stats["record_count"]
    requested_page = _integer_arg(args, "page", minimum=1) or 1
    page_count = max(1, (total_records + per_page - 1) // per_page)
    page = min(max(requested_page, 1), page_count)
    offset = (page - 1) * per_page

    records = database.execute(
        f"""
        SELECT *
        FROM proerd_records
        {where_clause}
        ORDER BY {sort_expression} {sort_direction},
                 CASEFOLD(municipality),
                 CASEFOLD(instructor_name),
                 id
        LIMIT ? OFFSET ?
        """,
        [*parameters, per_page, offset],
    ).fetchall()

    segment_columns = (
        ("Kids", "students_kids", "#b65034"),
        ("5º ano", "students_fifth", "#2e7766"),
        ("7º ano", "students_seventh", "#b77b19"),
        ("Ensino Médio", "students_high_school", "#3e739d"),
    )
    segment_select = ", ".join(
        f"COALESCE(SUM({column}), 0) AS {column}"
        for _label, column, _color in segment_columns
    )
    segment_totals = database.execute(
        f"SELECT {segment_select} FROM proerd_records {where_clause}",
        parameters,
    ).fetchone()
    students_total = max(stats["total_students"], 1)
    segments = [
        {
            "label": label,
            "value": segment_totals[column],
            "percentage": round(segment_totals[column] * 100 / students_total, 1),
            "color": color,
        }
        for label, column, color in segment_columns
    ]

    top_municipalities = database.execute(
        f"""
        SELECT municipality, SUM(total_students) AS students
        FROM proerd_records
        {where_clause}
        GROUP BY municipality
        ORDER BY students DESC, CASEFOLD(municipality)
        LIMIT 8
        """,
        parameters,
    ).fetchall()
    municipality_max = max(
        (row["students"] for row in top_municipalities),
        default=1,
    )
    municipality_chart = [
        {
            "label": row["municipality"],
            "value": row["students"],
            "percentage": round(row["students"] * 100 / municipality_max, 1),
        }
        for row in top_municipalities
    ]

    crpm_totals = database.execute(
        f"""
        SELECT crpm, SUM(total_students) AS students
        FROM proerd_records
        {where_clause}
        GROUP BY crpm
        ORDER BY students DESC, CASEFOLD(crpm)
        """,
        parameters,
    ).fetchall()
    crpm_max = max((row["students"] for row in crpm_totals), default=1)
    crpm_chart = [
        {
            "label": row["crpm"],
            "value": row["students"],
            "percentage": round(row["students"] * 100 / crpm_max, 1),
        }
        for row in crpm_totals
    ]

    filter_options = {
        "crpms": [
            row[0]
            for row in database.execute(
                "SELECT DISTINCT crpm FROM proerd_records ORDER BY crpm"
            )
        ],
        "municipalities": [
            row[0]
            for row in database.execute(
                "SELECT municipality FROM proerd_records "
                "GROUP BY municipality ORDER BY CASEFOLD(municipality)"
            )
        ],
        "years": [
            row[0]
            for row in database.execute(
                "SELECT DISTINCT year FROM proerd_records ORDER BY year DESC"
            )
        ],
        "roles": [
            row[0]
            for row in database.execute(
                "SELECT role FROM proerd_records "
                "GROUP BY role ORDER BY CASEFOLD(role)"
            )
        ],
        "post_grads": [
            row[0]
            for row in database.execute(
                "SELECT post_grad FROM proerd_records "
                "GROUP BY post_grad ORDER BY CASEFOLD(post_grad)"
            )
        ],
        "ais": [
            row[0]
            for row in database.execute(
                "SELECT ais FROM proerd_records "
                "GROUP BY ais ORDER BY CASEFOLD(ais)"
            )
        ],
        "stages": [
            {"value": value, "label": option["label"]}
            for value, option in STAGE_FILTERS.items()
        ],
        "sorts": [
            {"value": value, "label": option["label"]}
            for value, option in SORT_OPTIONS.items()
        ],
        "orders": [
            {"value": "asc", "label": "Crescente"},
            {"value": "desc", "label": "Decrescente"},
        ],
    }
    metadata = {
        row["key"]: row["value"]
        for row in database.execute("SELECT key, value FROM app_meta")
    }
    filter_query = {
        key: value
        for key, value in filters.items()
        if value not in ("", None)
    }
    current_query = dict(filter_query)
    if page > 1:
        current_query["page"] = page

    return {
        "filters": filters,
        "filter_query": filter_query,
        "current_query": current_query,
        "filter_options": filter_options,
        "stats": stats,
        "average_students_per_class": round(
            stats["total_students"] / stats["total_classes"],
            1,
        )
        if stats["total_classes"]
        else 0,
        "segments": segments,
        "municipality_chart": municipality_chart,
        "crpm_chart": crpm_chart,
        "records": records,
        "page": page,
        "page_count": page_count,
        "metadata": metadata,
    }


def get_record(record_id):
    return get_db().execute(
        "SELECT * FROM proerd_records WHERE id = ?",
        (record_id,),
    ).fetchone()


def _with_calculated_totals(data):
    record = dict(data)
    record["total_classes"] = sum(int(record[field]) for field in CLASS_FIELDS)
    record["total_students"] = sum(int(record[field]) for field in STUDENT_FIELDS)
    return record


def create_record(data):
    data = _with_calculated_totals(data)
    columns = EDITABLE_FIELDS
    placeholders = ", ".join("?" for _column in columns)
    database = get_db()
    returning = " RETURNING id" if database.is_postgres else ""
    cursor = database.execute(
        f"INSERT INTO proerd_records ({', '.join(columns)}) "
        f"VALUES ({placeholders}){returning}",
        tuple(data[column] for column in columns),
    )
    record_id = (
        cursor.fetchone()["id"]
        if database.is_postgres
        else cursor.lastrowid
    )
    database.commit()
    return record_id


def update_record(record_id, data):
    data = _with_calculated_totals(data)
    assignments = ", ".join(f"{column} = ?" for column in EDITABLE_FIELDS)
    cursor = get_db().execute(
        f"UPDATE proerd_records SET {assignments}, "
        "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (*[data[column] for column in EDITABLE_FIELDS], record_id),
    )
    get_db().commit()
    return cursor.rowcount


def delete_record(record_id):
    cursor = get_db().execute(
        "DELETE FROM proerd_records WHERE id = ?",
        (record_id,),
    )
    get_db().commit()
    return cursor.rowcount
