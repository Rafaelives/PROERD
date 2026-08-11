import sys
import unittest
from unittest.mock import Mock, patch

import migrate_sqlite_to_postgres as migration


class MigrationStartupTestCase(unittest.TestCase):
    def test_ensure_skips_sqlite_after_initial_migration(self):
        database = Mock(is_postgres=True)

        with (
            patch.object(sys, "argv", ["migrate_sqlite_to_postgres.py", "--ensure"]),
            patch.object(migration, "_database_url", return_value="postgresql://db"),
            patch.object(migration, "_connect_database", return_value=database),
            patch.object(
                migration,
                "_ensure_already_completed",
                return_value=True,
            ) as ensure_completed,
            patch.object(migration, "_open_source") as open_source,
        ):
            result = migration.main()

        self.assertEqual(result, 0)
        ensure_completed.assert_called_once_with(database)
        open_source.assert_not_called()
        database.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
