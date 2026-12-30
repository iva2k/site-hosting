"""No entry point lets a client fake a header that Traefik manages, such as X_Auth_User for X-Auth-User."""

import re
import unittest
from pathlib import Path

import yaml


class AliasHeaders(unittest.TestCase):
    def test_every_entry_point_deletes_them(self):
        compose = yaml.safe_load(Path("edge/docker-compose.yml").read_text("utf-8"))
        flags = compose["services"]["traefik"]["command"]
        names = {match[1] for flag in flags if (match := re.match(r"--entrypoints\.(\w+)\.address=", flag))}
        self.assertEqual(names, {"web", "websecure"})
        for name in names:
            self.assertIn(f"--entrypoints.{name}.http.aliasheadersstrategy=delete", flags)
