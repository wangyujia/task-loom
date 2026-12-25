from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tloom import config
from tloom.config import load_config, migrate_legacy_home


class MigrateHomeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.mkdtemp(prefix="tloom-home-", dir="/tmp")
        self.legacy = os.path.join(self.home, ".task-loom")
        self.current = os.path.join(self.home, ".tloom")
        os.makedirs(self.legacy)
        self.db_path = os.path.join(self.legacy, "tasks.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE tasks (id TEXT, artifacts_json TEXT, result_json TEXT, inputs TEXT)"
        )
        conn.execute(
            "INSERT INTO tasks VALUES (?, ?, ?, ?)",
            (
                "t1",
                '{"log": "%s/artifacts/a/log.txt"}' % self.legacy,
                None,
                '[{"artifacts": {"log": "%s/artifacts/a/log.txt"}}]' % self.legacy,
            ),
        )
        conn.commit()
        conn.close()

    def test_load_config_does_not_move_legacy_home(self) -> None:
        with patch.object(config, "HOME_DIR", self.current), patch.object(
            config, "LEGACY_HOME_DIR", self.legacy
        ):
            load_config(
                {
                    "db_path": os.path.join(self.home, "other.db"),
                    "lock_path": os.path.join(self.home, "other.lock"),
                    "artifacts_dir": os.path.join(self.home, "artifacts"),
                }
            )
        self.assertTrue(os.path.isdir(self.legacy))
        self.assertFalse(os.path.isdir(self.current))

    def test_migrate_rewrites_inputs_and_replaces_empty_home(self) -> None:
        os.makedirs(os.path.join(self.current, "artifacts"))
        with patch.object(config, "HOME_DIR", self.current), patch.object(
            config, "LEGACY_HOME_DIR", self.legacy
        ):
            migrate_legacy_home()
        self.assertFalse(os.path.isdir(self.legacy))
        conn = sqlite3.connect(os.path.join(self.current, "tasks.db"))
        artifacts, inputs = conn.execute(
            "SELECT artifacts_json, inputs FROM tasks WHERE id='t1'"
        ).fetchone()
        conn.close()
        self.assertIn(self.current, artifacts)
        self.assertIn(self.current, inputs)
        self.assertNotIn(".task-loom", artifacts)
        self.assertNotIn(".task-loom", inputs)

    def test_migrate_refuses_two_databases(self) -> None:
        os.makedirs(self.current)
        open(os.path.join(self.current, "tasks.db"), "w", encoding="utf-8").close()
        with patch.object(config, "HOME_DIR", self.current), patch.object(
            config, "LEGACY_HOME_DIR", self.legacy
        ):
            with self.assertRaises(RuntimeError):
                migrate_legacy_home()
        self.assertTrue(os.path.isfile(self.db_path))
