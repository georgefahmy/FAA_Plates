"""
Unit tests for Dynon Aviation & Obstacle Database Downloader.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from enhancer.dynon_nav_downloader import (
    DEFAULT_DYNON_NAV_DIR,
    download_dynon_database,
    fetch_available_dynon_databases,
    prune_old_duc_files,
)


class TestDynonNavDownloader(unittest.TestCase):
    def test_fetch_available_dynon_databases(self):
        dbs = fetch_available_dynon_databases()
        self.assertIsInstance(dbs, list)
        self.assertGreater(len(dbs), 0)

        first = dbs[0]
        self.assertIn("filename", first)
        self.assertTrue(first["filename"].endswith(".duc"))
        self.assertIn("url", first)
        self.assertIn("aviation_validity", first)
        self.assertIn("obstacle_validity", first)
        self.assertIn("label", first)

    def test_default_dir(self):
        self.assertEqual(
            DEFAULT_DYNON_NAV_DIR,
            Path("/Users/GFahmy/Documents/RV-7/Software/sv_software"),
        )

    def test_skip_existing_and_prune_old_duc(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            cur = root / "FAA_av2612_ob2607.duc"
            old = root / "FAA_av2611_ob2606.duc"
            firmware = root / "SkyView_17_6_0_US_Package.duc"
            cur.write_bytes(b"current")
            old.write_bytes(b"old")
            firmware.write_bytes(b"keep-firmware")

            with patch("enhancer.dynon_nav_downloader.urllib.request.urlopen") as mock_open:
                out = download_dynon_database(
                    url="https://dynonavionics.com/downloads/FAA_av2612_ob2607.duc",
                    dest_dir=root,
                    filename="FAA_av2612_ob2607.duc",
                    skip_if_exists=True,
                    prune_old=True,
                )

            mock_open.assert_not_called()
            self.assertEqual(out, cur.resolve())
            self.assertTrue(cur.is_file())
            self.assertFalse(old.exists())
            self.assertTrue(firmware.is_file())
            self.assertEqual(prune_old_duc_files(root, "FAA_av2612_ob2607.duc"), [])


if __name__ == "__main__":
    unittest.main()
