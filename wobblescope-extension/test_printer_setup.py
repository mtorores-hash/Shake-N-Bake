"""Printer-setup verification using a simulated Moonraker, with no printer writes."""

from email import policy
from email.parser import BytesParser
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import printer_setup as setup


HOST = "http://k1.local:7125"
ROOT = "/usr/data/printer_data/config"
ACTIVE = "sub/printer.cfg"
MANAGED = "sub/" + setup.MANAGED_FILE
FOOTER = (b"#*# <---------------------- SAVE_CONFIG ---------------------->\r\n"
          b"#*# DO NOT EDIT THIS BLOCK OR BELOW. The contents are auto-generated.\r\n"
          b"#*#\r\n#*# [input_shaper]\r\n#*# shaper_freq_x = 102.4\r\n")
ORIGINAL = b"# retained\r\n[include addons/*.cfg]\r\n[printer]\r\nkinematics: corexy\r\n\r\n" + FOOTER


class Moonraker:
    def __init__(self):
        self.files = {ACTIVE: ORIGINAL, "sub/addons/settings.cfg": b"[adxl345]\ncs_pin: rpi:None\n"}
        self.operations = []
        self.status = "ready"
        self.print_state = "standby"
        self.idle_state = "Ready"
        self.permissions = "rw"
        self.known = {"TEST_RESONANCES": "Run the configured resonance test"}
        self.config = {"resonance_tester": {"min_freq": "5"}, "adxl345": {}, "printer": {}}
        self.bad_write = None
        self.restart_loads = True

    def remote(self, base, path, body=None):
        self.operations.append((base, path, body))
        if path == "/printer/info":
            result = {"state": self.status, "hostname": "mock-k1", "config_file": ROOT + "/" + ACTIVE}
        elif path == setup.OBJECTS:
            result = {"status": {"print_stats": {"state": self.print_state},
                                 "idle_timeout": {"state": self.idle_state},
                                 "configfile": {"config": self.config}}}
        elif path == "/printer/gcode/help":
            result = self.known
        elif path == "/server/files/roots":
            result = [{"name": "config", "path": ROOT, "permissions": self.permissions}]
        elif path == "/server/files/list?root=config":
            result = [{"path": path} for path in self.files]
        elif path == "/printer/restart" and body == {}:
            if self.restart_loads:
                self.load_expected_macros()
            result = "ok"
        elif path == "/status":
            return {"service": "shake-n-bake-pi", "state": "idle", "source": "pi"}
        else:
            raise AssertionError((path, body))
        return {"result": result}

    def load_expected_macros(self):
        for name, steps in setup.GCODE.items():
            self.config["gcode_macro " + name.lower()] = {"gcode": "\n  ".join(steps)}
            self.known[name] = "Shake-n-Bake test"

    def download(self, base, path):
        self.operations.append((base, "download " + path, None))
        return self.files.get(path)

    def upload(self, base, path, data):
        self.operations.append((base, "upload " + path, data))
        self.files[path] = b"incorrect response" if path == self.bad_write else data


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.moon = Moonraker()
        self.storage = TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        self.backups = Path(self.storage.name)

    def inspect(self):
        return setup.inspect_setup(HOST, "http://pi.local:8765", self.moon.remote, download=self.moon.download)

    def prepare(self):
        return setup.prepare_install(HOST, self.moon.remote, download=self.moon.download)

    def install(self, plan):
        return setup.install(HOST, plan["token"], self.moon.remote, backup_root=self.backups,
                             download=self.moon.download, upload=self.moon.upload)

    def activate(self):
        return setup.activate(HOST, self.moon.remote, download=self.moon.download, wait_s=0)

    def mutations(self):
        return [path for _, path, body in self.moon.operations if body is not None]

    def test_inspect_prepare_install_verify_activate_and_reuse(self):
        status = self.inspect()
        self.assertTrue(status["acquisition"]["connected"])
        self.assertTrue(status["install_required"])
        self.assertEqual(status["missing"], list(setup.REQUIRED))
        plan = self.prepare()
        self.assertEqual(plan["token"], self.prepare()["token"])
        self.assertEqual(self.mutations(), [])
        self.assertEqual([(row["path"], row["action"]) for row in plan["changes"]],
                         [(MANAGED, "create"), (ACTIVE, "update")])
        result = self.install(plan)
        self.assertEqual(result["uploaded"], [MANAGED, ACTIVE])
        self.assertTrue(result["requires_restart"])
        self.assertEqual(self.mutations(), ["upload " + MANAGED, "upload " + ACTIVE])
        self.assertEqual(self.moon.files[MANAGED], setup.MACRO_FILE)
        self.assertEqual(self.moon.files[ACTIVE].replace(
            f"[include {setup.MANAGED_FILE}]\r\n\r\n".encode(), b""), ORIGINAL)
        self.assertTrue(self.moon.files[ACTIVE].endswith(FOOTER))
        manifest = json.loads((Path(result["backup_directory"]) / "manifest.json").read_text())
        self.assertEqual(manifest["files"][0]["before_file"], None)
        entry = manifest["files"][1]
        self.assertEqual((Path(result["backup_directory"]) / entry["before_file"]).read_bytes(), ORIGINAL)
        self.assertTrue(self.inspect()["activation_pending"])
        loaded = self.activate()
        self.assertTrue(loaded["ready"])
        self.assertTrue(loaded["restart_requested"])
        self.assertEqual(loaded["installed"], list(setup.REQUIRED))
        self.assertEqual(self.activate()["restart_requested"], False)
        self.assertEqual(self.install(self.prepare())["uploaded"], [])
        self.assertEqual(self.mutations().count("/printer/restart"), 1)

    def test_config_or_idle_change_blocks_install_before_backup_or_mutation(self):
        plan = self.prepare()
        self.moon.files["sub/addons/settings.cfg"] += b"# external edit\n"
        with self.assertRaisesRegex(setup.SetupError, "changed after"):
            self.install(plan)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(list(self.backups.iterdir()), [])
        plan = self.prepare()
        self.moon.print_state = "paused"
        with self.assertRaisesRegex(setup.SetupError, "ready and idle"):
            self.install(plan)
        self.assertEqual(self.mutations(), [])

    def test_existing_disk_and_runtime_conflicts_are_rejected(self):
        self.moon.files[MANAGED] = b"# different content\n"
        with self.assertRaisesRegex(setup.SetupError, "differs"):
            self.prepare()
        del self.moon.files[MANAGED]
        self.moon.files["sub/addons/settings.cfg"] += b"\n[gcode_macro snb_frame_y]\ngcode: M112\n"
        with self.assertRaisesRegex(setup.SetupError, "SNB_FRAME_Y in"):
            self.prepare()
        self.moon.load_expected_macros()
        self.moon.config["gcode_macro snb_frame_y"]["gcode"] = "M112"
        self.assertFalse(self.inspect()["ready"])
        with self.assertRaisesRegex(setup.SetupError, "SNB_FRAME_Y"):
            self.prepare()
        self.assertEqual(self.mutations(), [])

    def test_wildcard_in_an_included_file_needs_no_extra_include(self):
        self.moon.files["sub/addons/settings.cfg"] += b"\n[include ../shake_n_bake*.cfg]\n"
        plan = self.prepare()
        self.assertEqual([item["path"] for item in plan["changes"]], [MANAGED])
        self.assertEqual(self.install(plan)["uploaded"], [MANAGED])
        self.assertEqual(self.moon.files[ACTIVE], ORIGINAL)
        self.assertTrue(self.inspect()["activation_pending"])

    def test_upload_verification_failure_leaves_primary_unmodified(self):
        self.moon.bad_write = MANAGED
        with self.assertRaisesRegex(setup.SetupError, "does not match the reviewed bytes"):
            self.install(self.prepare())
        self.assertEqual(self.mutations(), ["upload " + MANAGED])
        self.assertEqual(self.moon.files[ACTIVE], ORIGINAL)
        self.assertEqual(len(list(self.backups.iterdir())), 1)
        with self.assertRaisesRegex(setup.SetupError, "verified test macro files"):
            self.activate()

    def test_restart_timeout_reports_unconfirmed_activation_and_posts_only_once(self):
        self.install(self.prepare())
        self.moon.restart_loads = False
        status = self.activate()
        self.assertTrue(status["restart_requested"])
        self.assertFalse(status["ready"])
        self.assertTrue(status["activation_pending"])
        self.assertEqual(self.mutations().count("/printer/restart"), 1)

    def test_prepare_refuses_read_only_root_or_missing_prerequisites(self):
        self.moon.permissions = "r"
        with self.assertRaisesRegex(setup.SetupError, "read-only"):
            self.prepare()
        del self.moon.known["TEST_RESONANCES"]
        self.assertFalse(self.inspect()["supported"])
        with self.assertRaisesRegex(setup.SetupError, "TEST_RESONANCES"):
            self.prepare()
        self.assertEqual(self.mutations(), [])

    def test_multipart_upload_uses_config_root_path_and_checksum(self):
        data = b"file contents\r\n"
        captured = []

        def open_request(request, timeout):
            captured.append(request)
            return BytesIO(json.dumps({"item": {"path": MANAGED, "root": "config"}}).encode())

        with patch.object(setup.HTTP, "open", side_effect=open_request):
            setup._upload(HOST, MANAGED, data)
        request, = captured
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, HOST + "/server/files/upload")
        header = request.get_header("Content-type").encode()
        message = BytesParser(policy=policy.default).parsebytes(b"Content-Type: " + header + b"\r\n\r\n" + request.data)
        parts = {part.get_param("name", header="Content-Disposition"): part for part in message.iter_parts()}
        self.assertEqual(parts["root"].get_payload(), "config")
        self.assertEqual(parts["path"].get_payload(), "sub")
        self.assertEqual(parts["checksum"].get_payload(), setup._hash(data))
        self.assertEqual(parts["file"].get_filename(), setup.MANAGED_FILE)
        self.assertEqual(parts["file"].get_payload(decode=True), data)


if __name__ == "__main__":
    unittest.main()
