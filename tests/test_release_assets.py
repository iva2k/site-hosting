import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devtools import release_assets


class ReleaseAssets(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dist = Path(tmp.name)
        self.tag = "v1.6.0"
        self.files = ["iva2k_site_hosting-1.6.0-py3-none-any.whl", "iva2k_site_hosting-1.6.0.tar.gz", "SHA256SUMS"]
        for name in self.files:
            (self.dist / name).write_bytes(name.encode())
        self.assets = []
        self.exists = False
        self.uploads = []
        self.interrupt = False

    def gh(self, *args):
        if args[0] == "api":
            return json.dumps([[], [{"tag_name": self.tag, "prerelease": False}] if self.exists else []])
        self.assertEqual((args[0], args[2]), ("release", self.tag))
        if args[1] == "create":
            self.assertIn("--draft", args)
            self.assertFalse(self.exists)
            self.exists = True
        elif args[1] == "view":
            return json.dumps({"isDraft": True, "assets": self.assets})
        elif args[1] == "upload":
            for path in map(Path, args[3:]):
                self.uploads.append(path.name)
                digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
                self.assets.append({"name": path.name, "state": "uploaded", "digest": digest})
                if self.interrupt:
                    raise OSError("interrupted")
        elif args[1] == "delete-asset":
            self.assertEqual(args[3:], (self.files[0], "--yes"))
            self.assets.pop(0)
        else:
            self.fail(args)

    def test_retry_partial_then_complete(self):
        with patch.object(release_assets, "gh", self.gh):
            self.interrupt = True
            with self.assertRaisesRegex(OSError, "interrupted"):
                release_assets.stage(self.tag, self.dist)
            self.interrupt = False
            release_assets.stage(self.tag, self.dist)
            release_assets.stage(self.tag, self.dist)
            self.assertEqual(self.uploads, self.files)
            self.assets[0]["digest"] = "different"
            with self.assertRaisesRegex(ValueError, "differs"):
                release_assets.stage(self.tag, self.dist)
            self.assertEqual(self.uploads, self.files)

    def test_retry_empty_upload_placeholder(self):
        self.exists = True
        self.assets.append({"name": self.files[0], "size": 0, "state": "starter"})
        with patch.object(release_assets, "gh", self.gh):
            release_assets.stage(self.tag, self.dist)
        self.assertEqual(self.uploads, self.files)
