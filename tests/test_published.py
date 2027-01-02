"""Exercise release verification offline, using local downloads."""

from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import published


class Published(unittest.TestCase):
    def test_cached_missing_release(self):
        def response(*names):
            return io.BytesIO(json.dumps({"urls": [{"filename": name} for name in names]}).encode())

        missing = [HTTPError("url", 404, "Not Found", {}, None) for _ in range(8)]
        with (
            patch.object(
                published.urllib.request,
                "urlopen",
                side_effect=[*missing, response("wheel"), response("wheel", "source")],
            ),
            patch.object(published.time, "sleep") as sleep,
            redirect_stdout(io.StringIO()) as log,
        ):
            files = published.index_files("testpypi", "1.0.0")
        self.assertEqual(set(files), {"wheel", "source"})
        self.assertGreater(sum(call.args[0] for call in sleep.call_args_list[:-1]), 60)
        lines = log.getvalue().splitlines()
        self.assertEqual(len(lines), 10)
        self.assertIn("HTTP 404", lines[7])
        self.assertIn("1 file", lines[8])
        self.assertIn("2 file", lines[9])

    def test_index_timeout(self):
        for files in (None, {"wheel": {}}):
            with (
                self.subTest(files=files),
                patch.object(published, "lookup", return_value=files) as lookup,
                patch.object(published.time, "sleep") as sleep,
                redirect_stdout(io.StringIO()) as log,
            ):
                with self.assertRaisesRegex(RuntimeError, "pypi.*1.0.0.*Re-run failed jobs"):
                    published.index_files("pypi", "1.0.0")
                self.assertGreaterEqual(sum(call.args[0] for call in sleep.call_args_list), 300)
                self.assertEqual(sleep.call_count, lookup.call_count - 1)
                self.assertEqual(len(log.getvalue().splitlines()), lookup.call_count)

    def test_distributions(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(published, "index_files") as index:
            dist = Path(tmp)
            out = dist / "download"
            out.mkdir()
            wheel = dist / "iva2k_site_hosting-1.0.0-py3-none-any.whl"
            source = dist / "iva2k_site_hosting-1.0.0.tar.gz"
            files = {}
            manifest = b""
            for file in (wheel, source):
                file.write_bytes(file.name.encode())
                digest = hashlib.sha256(file.read_bytes()).hexdigest()
                files[file.name] = {"url": file.as_uri(), "digests": {"sha256": digest}}
                manifest += f"{digest}  {file.name}\n".encode()
            (dist / "SHA256SUMS").write_bytes(manifest)
            index.return_value = files
            self.assertEqual(published.verify("testpypi", out, dist), (out / wheel.name, "1.0.0"))
            index.assert_called_once_with("testpypi", "1.0.0")
            published.verify("pypi", out, dist)
            self.assertEqual((out / source.name).read_bytes(), source.read_bytes())
            with patch.object(published, "lookup") as lookup:
                lookup.return_value = None
                self.assertTrue(published.prepare("pypi", dist, dist / "both"))
                self.assertEqual({p.name for p in (dist / "both").iterdir()}, set(files))
                lookup.return_value = {wheel.name: files[wheel.name]}
                self.assertTrue(published.prepare("pypi", dist, dist / "partial"))
                self.assertEqual(list((dist / "partial").iterdir()), [dist / "partial" / source.name])
                lookup.return_value = files
                self.assertFalse(published.prepare("pypi", dist, dist / "done"))
                with self.assertRaisesRegex(ValueError, "already exists"):
                    published.prepare("testpypi", dist, dist / "test")
                lookup.return_value = {wheel.name: {"digests": {"sha256": "different"}}}
                with self.assertRaisesRegex(ValueError, "Conflicting"):
                    published.prepare("pypi", dist, dist / "bad")
            wheel.write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "Download differs"):
                published.verify("testpypi", out, dist)
            del files[source.name]
            with self.assertRaisesRegex(ValueError, "testpypi checksums"):
                published.verify("testpypi", out, dist)
