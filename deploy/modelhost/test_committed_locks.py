"""Check the committed modelhost locks without downloading or loading weights."""

import hashlib
import json
from pathlib import Path
import unittest

from szl_modelhost import fingerprint


class CommittedLockTests(unittest.TestCase):
    def test_pinned_models_resolve_to_the_recorded_base(self):
        directory = Path(__file__).with_name("locks")
        for filename in ("cuda.json", "gate1.json"):
            with self.subTest(lock=filename):
                lock = json.loads((directory / filename).read_text(encoding="utf-8"))
                bases = lock["bases"]
                self.assertTrue(bases)
                for key, base in bases.items():
                    with self.subTest(base=base["repo"]):
                        self.assertRegex(base["revision"], r"^[a-f0-9]{40}\Z")
                        identity = f"{base['repo']}@{base['revision']}".encode("utf-8")
                        self.assertEqual(key, hashlib.sha256(identity).hexdigest()[:24])

                pinned = {name: spec for name, spec in lock["models"].items()
                          if spec["status"] == "pinned"}
                self.assertTrue(pinned)
                for name, spec in pinned.items():
                    with self.subTest(model=name):
                        self.assertIn(spec["base_key"], bases)
                        base = bases[spec["base_key"]]
                        # A different, valid base key must not silently rebind an adapter.
                        self.assertEqual(fingerprint(spec, base), spec["artifact_fingerprint"])
