"""Migra o banco SQLite local do PROERD para PostgreSQL com verificacao.

O destino e lido exclusivamente de DATABASE_URL. O script nunca imprime a
URL de conexao nem valores dos registros.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from proerd_data import (
    CLASS_FIELDS,
    EDITABLE_FIELDS,
    POSTGRES_DATABASE_SCHEMA,
    POSTGRES_INIT_LOCK_KEYS,
    STUDENT_FIELDS,
    _connect_database,
)


SOURCE_DATABASE = Path(__file__).resolve().parent / "instance" / "proerd.db"
MIGRATION_MARKER_KEY = "sqlite_migrated_at"
TIMESTAMP_FIELDS = ("created_at", "updated_at")
RECORD_COLUMNS = (
    "id",
    "source_row",
    *EDITABLE_FIELDS,
    *TIMESTAMP_FIELDS,
)


class MigrationError(RuntimeError):
    """Erro esperado que pode ser mostrado sem revelar dados sensiveis."""


def _parse_args():
    parser = argparse.ArgumentParser(
        description=(
            "Migra instance/proerd.db para o PostgreSQL indicado por "
            "DATABASE_URL."
        )
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--replace",
        action="store_true",
        help=(
            "substitui os dados das tabelas PROERD no destino; use somente "
            "apos criar um backup"
        ),
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="compara origem e destino sem modificar o PostgreSQL",
    )
    mode.add_argument(
        "--ensure",
        action="store_true",
        help=(
            "migra quando o destino esta vazio ou preserva um destino que "
            "ja possui o marcador da carga inicial"
        ),
    )
    return parser.parse_args()


def _database_url():
    value = (os.getenv("DATABASE_URL") or "").strip()
    if not value:
        raise MigrationError("DATABASE_URL nao foi definida.")

    try:
        scheme = urlsplit(value).scheme.lower()
    except ValueError as error:
        raise MigrationError("DATABASE_URL PostgreSQL invalida.") from error
    if (
        scheme not in {"postgres", "postgresql"}
        or not value.startswith(("postgres://", "postgresql://"))
    ):
        raise MigrationError("DATABASE_URL deve apontar para PostgreSQL.")
    return value


def _open_source():
    if not SOURCE_DATABASE.is_file():
        raise MigrationError(
            "Banco de origem nao encontrado em instance/proerd.db."
        )

    connection = sqlite3.connect(
        f"{SOURCE_DATABASE.resolve().as_uri()}?mode=ro",
        uri=True,
    )
    connection.row_factory = sqlite3.Row
    # O BEGIN vem antes da verificacao para que integridade e dados pertençam
    # ao mesmo snapshot imutavel da origem.
    connection.execute("BEGIN")
    integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        connection.close()
        raise MigrationError("A verificacao de integridade do SQLite falhou.")
    return connection


def _summary(connection):
    row = connection.execute(
        """
        SELECT
            COUNT(*) AS record_count,
            COALESCE(SUM(total_classes), 0) AS total_classes,
            COALESCE(SUM(total_students), 0) AS total_students
        FROM proerd_records
        """
    ).fetchone()
    return tuple(int(row[index]) for index in range(3))


def _validate_component_totals(records, label):
    for record in records:
        class_total = sum(int(record[field]) for field in CLASS_FIELDS)
        student_total = sum(int(record[field]) for field in STUDENT_FIELDS)
        if int(record["total_classes"]) != class_total:
            raise MigrationError(
                f"Total de turmas inconsistente no {label}, registro "
                f"ID {record['id']}."
            )
        if int(record["total_students"]) != student_total:
            raise MigrationError(
                f"Total de alunos inconsistente no {label}, registro "
                f"ID {record['id']}."
            )


def _read_source(connection):
    columns = ", ".join(RECORD_COLUMNS)
    records = connection.execute(
        f"SELECT {columns} FROM proerd_records ORDER BY id"
    ).fetchall()
    metadata = connection.execute(
        "SELECT key, value FROM app_meta ORDER BY key"
    ).fetchall()

    if not records:
        raise MigrationError("O banco SQLite de origem nao possui registros.")

    _validate_component_totals(records, "SQLite")
    summary = (
        len(records),
        sum(int(record["total_classes"]) for record in records),
        sum(int(record["total_students"]) for record in records),
    )
    return records, metadata, summary


def _relations(database):
    return database.execute(
        """
        SELECT
            to_regclass('proerd_records') AS records_table,
            to_regclass('app_meta') AS meta_table
        """
    ).fetchone()


def _target_counts(database, relations):
    records_count = 0
    metadata_count = 0
    if relations["records_table"] is not None:
        records_count = int(
            database.execute("SELECT COUNT(*) FROM proerd_records").fetchone()[0]
        )
    if relations["meta_table"] is not None:
        metadata_count = int(
            database.execute("SELECT COUNT(*) FROM app_meta").fetchone()[0]
        )
    return records_count, metadata_count


def _canonical_timestamp(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as error:
            raise MigrationError("Timestamp invalido durante a verificacao.") from error

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _canonical_record(record):
    values = []
    for field in RECORD_COLUMNS:
        value = record[field]
        if field in TIMESTAMP_FIELDS:
            value = _canonical_timestamp(value)
        values.append(value)
    return tuple(values)


def _validate_destination(database, source_records, source_metadata, summary):
    relations = _relations(database)
    if any(relations[name] is None for name in ("records_table", "meta_table")):
        raise MigrationError("Schema PROERD ausente ou incompleto no destino.")

    destination_summary = _summary(database)
    if destination_summary != summary:
        raise MigrationError(
            "Validacao agregada falhou no destino "
            "(quantidade de registros, turmas ou alunos)."
        )

    columns = ", ".join(RECORD_COLUMNS)
    destination_records = database.execute(
        f"SELECT {columns} FROM proerd_records ORDER BY id"
    ).fetchall()
    _validate_component_totals(destination_records, "PostgreSQL")

    if len(destination_records) != len(source_records):
        raise MigrationError("Quantidade detalhada de registros divergente.")

    for source, destination in zip(source_records, destination_records):
        if _canonical_record(source) != _canonical_record(destination):
            raise MigrationError(
                f"Conteudo divergente no registro ID {source['id']}."
            )

    destination_metadata = database.execute(
        "SELECT key, value FROM app_meta ORDER BY key"
    ).fetchall()
    source_meta_values = {row["key"]: row["value"] for row in source_metadata}
    destination_meta_values = {
        row["key"]: row["value"] for row in destination_metadata
    }
    if any(
        destination_meta_values.get(key) != value
        for key, value in source_meta_values.items()
    ):
        raise MigrationError("Metadados app_meta divergentes no destino.")
    if MIGRATION_MARKER_KEY not in destination_meta_values:
        raise MigrationError("Marcador da migracao SQLite ausente no destino.")

    sequence = database.execute(
        """
        WITH identity_sequence AS (
            SELECT pg_get_serial_sequence(
                'proerd_records',
                'id'
            ) AS sequence_name
        )
        SELECT
            identity_sequence.sequence_name,
            pg_sequence_last_value(
                identity_sequence.sequence_name::regclass
            ) AS last_value,
            (SELECT MAX(id) FROM proerd_records) AS maximum_id
        FROM identity_sequence
        """
    ).fetchone()
    if sequence["sequence_name"] is None or sequence["last_value"] is None:
        raise MigrationError("Sequencia de IDs ausente ou nao inicializada.")
    if int(sequence["last_value"]) < int(sequence["maximum_id"]):
        raise MigrationError("Sequencia de IDs esta atras do maior ID migrado.")


def _insert_data(database, records, metadata):
    columns = ", ".join(RECORD_COLUMNS)
    placeholders = ", ".join("?" for _column in RECORD_COLUMNS)
    database.executemany(
        f"INSERT INTO proerd_records ({columns}) VALUES ({placeholders})",
        [tuple(record[column] for column in RECORD_COLUMNS) for record in records],
    )
    metadata_rows = [tuple(row) for row in metadata]
    metadata_rows.append(
        (MIGRATION_MARKER_KEY, datetime.now(timezone.utc).isoformat())
    )
    database.executemany(
        "INSERT INTO app_meta (key, value) VALUES (?, ?)",
        metadata_rows,
    )
    sequence_value = database.execute(
        """
        SELECT setval(
            pg_get_serial_sequence('proerd_records', 'id'),
            (SELECT MAX(id) FROM proerd_records),
            true
        )
        """
    ).fetchone()[0]
    maximum_id = max(int(record["id"]) for record in records)
    if sequence_value is None or int(sequence_value) != maximum_id:
        raise MigrationError("Nao foi possivel ajustar a sequencia de IDs.")


def _check(database, source_records, source_metadata, summary):
    database.execute(
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    _validate_destination(
        database,
        source_records,
        source_metadata,
        summary,
    )
    database.rollback()
    print(
        "Verificacao concluida: "
        f"{summary[0]} registros, {summary[1]} turmas e "
        f"{summary[2]} alunos coincidem."
    )


def _ensure_already_completed(database):
    """Retorna True para uma carga pronta sem depender do SQLite de origem."""
    relations = _relations(database)
    records_count, metadata_count = _target_counts(database, relations)
    markers = set()
    if relations["meta_table"] is not None:
        marker_rows = database.execute(
            """
            SELECT key
            FROM app_meta
            WHERE key IN (?, ?)
            """,
            (MIGRATION_MARKER_KEY, "spreadsheet_imported_at"),
        ).fetchall()
        markers = {row["key"] for row in marker_rows}
    database.rollback()

    if MIGRATION_MARKER_KEY in markers:
        if relations["records_table"] is None:
            raise MigrationError(
                "O marcador existe, mas a tabela de registros esta ausente. "
                "Restaure um backup antes de continuar."
            )
        if "spreadsheet_imported_at" not in markers:
            raise MigrationError(
                "O marcador existe, mas os metadados da carga inicial estao "
                "incompletos. Restaure um backup antes de continuar."
            )
        try:
            columns = ", ".join(RECORD_COLUMNS)
            database.execute(
                f"SELECT {columns} FROM proerd_records LIMIT 0"
            )
            database.rollback()
        except Exception as error:
            database.rollback()
            raise MigrationError(
                "O schema de registros esta incompleto. Restaure um backup "
                "antes de continuar."
            ) from error
        print("Migracao inicial ja concluida; dados atuais preservados.")
        return True

    if records_count > 0 or metadata_count > 0:
        raise MigrationError(
            "O destino contem dados sem o marcador de migracao. "
            "Use --check para comparar ou --replace apos criar um backup."
        )
    return False


def _migrate(database, source_records, source_metadata, summary, replace):
    try:
        database.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        database.execute("SET LOCAL TIME ZONE 'UTC'")
        database.execute(
            "SELECT pg_advisory_xact_lock(?, ?)",
            POSTGRES_INIT_LOCK_KEYS,
        )

        relations = _relations(database)
        records_count, metadata_count = _target_counts(database, relations)
        destination_has_data = records_count > 0 or metadata_count > 0
        if destination_has_data and not replace:
            raise MigrationError(
                "O destino nao esta vazio. Use --check para comparar ou "
                "--replace, apos criar um backup, para substituir os dados."
            )

        database.executescript(POSTGRES_DATABASE_SCHEMA)
        if destination_has_data:
            database.execute(
                "TRUNCATE TABLE proerd_records, app_meta RESTART IDENTITY"
            )

        _insert_data(database, source_records, source_metadata)
        _validate_destination(
            database,
            source_records,
            source_metadata,
            summary,
        )
        database.commit()
    except Exception:
        database.rollback()
        raise

    action = "substituidos" if destination_has_data else "migrados"
    print(
        f"Dados {action}: {summary[0]} registros, {summary[1]} turmas e "
        f"{summary[2]} alunos."
    )


def main():
    args = _parse_args()
    source = None
    destination = None
    try:
        database_url = _database_url()
        destination = _connect_database(database_url)
        if not destination.is_postgres:
            raise MigrationError("O destino recusou a conexao PostgreSQL.")

        if args.ensure and _ensure_already_completed(destination):
            return 0

        source = _open_source()
        source_records, source_metadata, summary = _read_source(source)
        source.rollback()
        source.close()
        source = None

        if args.check:
            _check(destination, source_records, source_metadata, summary)
        elif args.ensure:
            _migrate(
                destination,
                source_records,
                source_metadata,
                summary,
                replace=False,
            )
        else:
            _migrate(
                destination,
                source_records,
                source_metadata,
                summary,
                args.replace,
            )
        return 0
    except MigrationError as error:
        if destination is not None:
            destination.rollback()
        print(f"Erro: {error}", file=sys.stderr)
        return 2
    except Exception as error:
        if destination is not None:
            destination.rollback()
        print(
            "Erro inesperado durante a migracao "
            f"({type(error).__name__}). A transacao foi revertida; "
            "detalhes foram omitidos para proteger credenciais.",
            file=sys.stderr,
        )
        return 1
    finally:
        if destination is not None:
            destination.close()
        if source is not None:
            source.close()


if __name__ == "__main__":
    raise SystemExit(main())
