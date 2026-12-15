"""P1 cannot run a second discovery model, including through the legacy API."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from documents.extraction_contracts import Preparation


class TestDiscovery(unittest.TestCase):
    def test_profile_is_closed_and_explicit_mapping_is_exclusive(self):
        for extra in (
            {"source_profile": "retail-v1"},
            {"discovery": {"tables": {"t1": {}}, "files": {}, "sections": {}}},
            {"discovery": {"tables": {}, "files": {}, "sections": {}}},
        ):
            with self.assertRaises(ValueError):
                Preparation(goal="资料", tables=[], fragments=[], **extra)

    def test_orphaned_legacy_cli_still_fences_release(self):
        from documents.plugin import retire_parser

        with (
            TemporaryDirectory() as tmp,
            patch("documents.plugin.prepare_directory", return_value=Path(tmp)),
            patch("cleaning.isolation.attempt_active", return_value=True) as active,
        ):
            (Path(tmp) / ".p1-discovery").touch()
            self.assertFalse(retire_parser("user", uuid4()))
            active.assert_called_once()
            self.assertTrue((Path(tmp) / ".p1-retired").exists())
