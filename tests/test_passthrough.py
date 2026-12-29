"""The edge passes the certificate checks for chosen names to another service."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

EDGE = yaml.safe_load(Path("tests/edge.yaml").read_text("utf-8"))


class Passthrough(unittest.TestCase):
    def render(self, setting=None, **config):
        with tempfile.TemporaryDirectory() as tmp:
            data = {**EDGE, **config}
            if setting is not None:
                data["acme_passthrough"] = setting
            source = Path(tmp) / "edge.yaml"
            source.write_text(yaml.safe_dump(data), "utf-8")
            result = subprocess.run(
                [sys.executable, "edge/deploy.py", "server", "--config", source, "--render-only", tmp],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                env=None,
            )
            if result.returncode:
                return None, None, result.stderr
            read = [(Path(tmp) / name).read_text("utf-8") for name in ("docker-compose.yml", "dynamic/routes.yml")]
            return *read, result.stdout

    def test_render(self):
        compose, routes, _ = self.render()
        self.assertNotIn("allowacmebypass", compose)
        new_compose, new_routes, summary = self.render(
            [
                {"url": "http://127.0.0.1:8402", "labels": ["imap", "smtp"]},
                {"url": "http://127.0.0.2", "hosts": ["calls.test"]},
            ]
        )
        self.assertIn("certificate checks for imap.*, smtp.*  ->  http://127.0.0.1:8402", summary)
        flag = '      - "--entrypoints.web.allowacmebypass=true"\n'
        self.assertEqual(new_compose.replace(flag, ""), compose)
        before, after = (yaml.safe_load(text)["http"] for text in (routes, new_routes))
        path = "PathPrefix(`/.well-known/acme-challenge/`)"
        self.assertEqual(
            after["routers"].pop("acme-passthrough-1"),
            {
                "rule": f"(HostRegexp(`^(imap|smtp)\\..+$`)) && {path}",
                "entryPoints": ["web"],
                "service": "acme-passthrough-1",
            },
        )
        self.assertEqual(after["routers"].pop("acme-passthrough-2")["rule"], f"(Host(`calls.test`)) && {path}")
        for number, url in ((1, "http://127.0.0.1:8402"), (2, "http://127.0.0.2")):
            service = after["services"].pop(f"acme-passthrough-{number}")
            self.assertEqual(service["loadBalancer"]["servers"], [{"url": url}])
        self.assertEqual(after, before)

    def test_refuse(self):
        url = "http://127.0.0.1:8402"
        for setting, why in (
            ([], "expected a list"),
            ({"url": url}, "expected a list"),
            ([{"url": url}], "either hosts or labels"),
            ([{"url": url, "hosts": ["a.test"], "labels": ["imap"]}], "either hosts or labels"),
            ([{"url": url, "labels": ["imap"], "port": 1}], "either hosts or labels"),
            ([{"url": url, "labels": ["imap.x"]}], "labels: expected"),
            ([{"url": url, "labels": "imap"}], "labels: expected"),
            ([{"url": url, "hosts": ["*.a.test"]}], "hosts: expected"),
            ([{"url": "https://127.0.0.1", "labels": ["imap"]}], "url: expected"),
            ([{"url": "http://127.0.0.1/path", "labels": ["imap"]}], "url: expected"),
            ([{"url": url, "labels": ["www"]}], "for www.example.test itself"),
            ([{"url": url, "hosts": ["dev.example.test"]}], "for dev.example.test itself"),
        ):
            with self.subTest(setting=setting):
                self.assertIn(why, self.render(setting)[2])

    def test_dns_names_can_be_passed(self):
        acme = {"email": "a@example.test", "tls_mode": "dns-01-wildcard", "dns_provider": "x"}
        self.assertIsNotNone(self.render([{"url": "http://127.0.0.1", "labels": ["www"]}], acme=acme)[0])
