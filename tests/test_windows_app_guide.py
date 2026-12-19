import base64
import json
import subprocess
import unittest
from unittest.mock import patch

from max_core.native_desktop import windows_app_guide as guide


class AppGuideTests(unittest.TestCase):
    def test_windows_only_and_fixed_modes(self):
        with patch.object(guide.sys, "platform", "linux"):
            with self.assertRaises(RuntimeError):
                guide.query("windows")
        with patch.object(guide.sys, "platform", "win32"):
            with self.assertRaises(ValueError):
                guide.query("arbitrary")

    def test_untrusted_labels_pass_as_data_not_script(self):
        marker = "'; do not run this as PowerShell"
        with (
            patch.object(guide.sys, "platform", "win32"),
            patch.object(
                guide.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, b'{"invoked":true}', b""),
            ) as runner,
        ):
            self.assertTrue(guide.query("invoke", control={"label": marker})["invoked"])
        args, kwargs = runner.call_args
        command = args[0]
        self.assertEqual(base64.b64decode(command[-1]).decode("utf-16-le"), guide._SCRIPT)
        self.assertNotIn(marker, guide._SCRIPT)
        self.assertEqual(json.loads(kwargs["input"])["control"]["label"], marker)
        self.assertEqual(kwargs["timeout"], 8)

    def test_local_guidance_is_bounded_and_marks_labels_untrusted(self):
        controls = [{"kind": "Button", "label": "A" * 150 + "\n\u202e!"}] * 60
        prompt = guide.guidance_prompt("Where do I go?", controls)
        self.assertLess(len(prompt), 2000)
        self.assertIn("untrusted app data", prompt)
        self.assertNotIn("\u202e", prompt)

    def test_rejects_empty_guidance(self):
        with self.assertRaises(ValueError):
            guide.guidance_prompt("Where?", [])
