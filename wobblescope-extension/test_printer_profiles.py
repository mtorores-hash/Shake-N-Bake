from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import UUID

from printer_profiles import (CAD_LAYOUT, DEFAULT_ID, DEFAULT_MOONRAKER, DEFAULT_PI, SITES,
                              ProfileConflict, ProfileError, Profiles)


class PrinterProfilesTests(unittest.TestCase):
    def test_multiple_physical_units_of_each_k1_model_keep_separate_ids(self):
        for model in ('k1-max','k1','k1c','k1-se'):
            first=self.new_profile(name=model+' A',model=model)
            second=self.new_profile(name=model+' B',model=model)
            self.assertNotEqual(first['id'],second['id'])
            self.assertEqual(first['model'],model)
            if model!='k1-max':self.assertTrue(all(s['position_mm'] is None for s in first['layout']['sensors']))
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name)
        self.profiles = Profiles(self.store)

    def new_profile(self, **updates):
        return self.profiles.save({"name": "Other printer", "moonraker_url": "http://printer-2.local:7125", **updates})

    def test_default_profile_persists_with_known_layout_and_stable_identity(self):
        first, = self.profiles.list()
        self.assertEqual(first["id"], DEFAULT_ID)
        self.assertEqual(first["moonraker_url"], DEFAULT_MOONRAKER)
        self.assertEqual(first["pi_url"], DEFAULT_PI)
        self.assertEqual(first["revision"], 1)
        self.assertEqual(datetime.fromisoformat(first["created_utc"]).tzinfo, timezone.utc)
        expected = json.loads(CAD_LAYOUT.read_text())
        self.assertEqual(first["layout"]["provenance"], expected["provenance"])
        self.assertEqual([s["position_mm"] for s in first["layout"]["sensors"]],
                         [s["position_mm"] for s in expected["sensors"]])
        self.assertEqual(Profiles(self.store).get(DEFAULT_ID), first)
        first["name"] = "Local return value changed"
        self.assertEqual(self.profiles.get(DEFAULT_ID)["name"], "K1 Max")

    def test_custom_has_unknown_coordinates_and_edits_roundtrip_with_provenance(self):
        first = self.new_profile(name="  Bench printer  ", moonraker_url="https://[::1]:7125/")
        self.assertEqual(str(UUID(first["id"])), first["id"])
        self.assertEqual(first["name"], "Bench printer")
        self.assertEqual(first["moonraker_url"], "https://[::1]:7125")
        self.assertEqual(first["model"], "custom")
        self.assertEqual([sensor["location_id"] for sensor in first["layout"]["sensors"]], list(SITES))
        self.assertTrue(all(sensor["position_mm"] is None for sensor in first["layout"]["sensors"]))
        rotated = [[0, -1, 0], [1, 0, 0], [0, 0, 1]]
        edited = self.profiles.save({"id": first["id"], "revision": first["revision"], "layout": {
            "coordinate_frame": {"origin": "Front corner fixture"},
            "sensors": [{"id": "S01", "location_id": "STEPPER-X", "name": "Motor plate",
                         "position_mm": [5, -1.5, 12], "orientation": rotated,
                         "coordinate_source": "cad_nominal", "axes_verified": True}],
        }})
        self.assertEqual(edited["id"], first["id"])
        self.assertEqual(edited["created_utc"], first["created_utc"])
        self.assertEqual(edited["revision"], 2)
        self.assertEqual(edited["layout"]["coordinate_source"], "mixed")
        sensor = edited["layout"]["sensors"][0]
        self.assertEqual(sensor["coordinate_source"], "user_entered")
        self.assertEqual(sensor["orientation"], rotated)
        self.assertEqual(sensor["orientation_source"], "user_entered")
        self.assertEqual(sensor["location_id"], "STEPPER-X")
        self.assertNotIn("axes_verified", sensor)
        self.assertIsNone(first["layout"]["sensors"][0]["position_mm"])
        self.assertEqual(Profiles(self.store).get(first["id"]), edited)

    def test_model_switch_changes_model_layout_defaults(self):
        new = self.new_profile(model="k1-max")
        self.assertEqual(new["layout"]["sensors"][7]["coordinate_source"], "cad_nominal")
        changed = self.profiles.save({"id": new["id"], "revision": 1, "model": "custom"})
        self.assertEqual(changed["layout"]["coordinate_source"], "unknown")
        self.assertTrue(all(row["position_mm"] is None for row in changed["layout"]["sensors"]))

    def test_invalid_urls_names_layouts_and_ids_leave_store_intact(self):
        record = self.new_profile()
        invalid = [
            {"name": " "}, {"name": "x" * 81}, {"pi_url": "ftp://pi.local"},
            {"moonraker_url": "http://me:secret@host"}, {"moonraker_url": "http://@host"},
            {"moonraker_url": "http://host:70001"}, {"pi_url": "https://host/?secret=abc"},
            {"pi_url": "https://host/subdir"}, {"id": "nonexistent"},
            {"layout": {"sensors": [{"id": "S02", "location_id": "U-FL"}]}},
            {"layout": {"sensors": [{"id": "S02", "position_mm": [0, 0]}]}},
            {"layout": {"sensors": [{"id": "S02", "position_mm": [0, True, 0]}]}},
            {"layout": {"sensors": [{"id": "S01", "orientation": [[-1, 0, 0], [0, 1, 0], [0, 0, 1]]}]}},
        ]
        for change in invalid:
            with self.subTest(change=tuple(change)):
                with self.assertRaises(ProfileError):
                    self.profiles.save({"id": record["id"], **change})
        self.assertEqual(self.profiles.get(record["id"]), record)

    def test_concurrent_requests_with_stale_revision_never_overwrite_the_winner(self):
        record = self.new_profile()
        barrier = Barrier(2)

        def edit(name):
            barrier.wait(2)
            try:
                return Profiles(self.store).save({"id": record["id"], "revision": 1, "name": name})
            except ProfileConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            edits = list(executor.map(edit, ["Alice", "Bob"]))
        saved, = (entry for entry in edits if entry)
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(self.profiles.get(record["id"]), saved)

    def test_failed_replace_leaves_previous_file_and_cleans_staging_file(self):
        record = self.new_profile()
        original = self.profiles.path.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError("locked file")):
            with self.assertRaises(PermissionError):
                self.profiles.save({"id": record["id"], "name": "Change"})
        self.assertEqual(self.profiles.path.read_bytes(), original)
        self.assertEqual(list(self.store.glob("printers-*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
