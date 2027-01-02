"""The mail hub without Docker: the inventory, its files, the check and the warning."""

import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from site_hosting import cli, mail_certs, mail_check, mail_config, mail_hub, mail_relay, mail_sender
from site_hosting.sites import parse

INVENTORY = """servers:
  router: {host: router.test, parts: [edge]}
  post: {host: post.test, parts: [mail]}
domains:
  - {name: shop.test, mail: send-receive}
  - {name: shop.example, alias_of: shop.test, mail: receive-only}
  - {name: idle.test, mail: none}
  - {name: other.test}
mail:
  host: mail.shop.test
  relay: out
  warn_to: ops@elsewhere.test
  certificate: {volume: acme, file: le.json, domain: shop.test}
  accounts:
    - {address: alerts@shop.test, relay: single}
relays:
  out: {host: smtp.out.test, port: 587, user: hub, secret: out-pw, spf: "include:spf.out.test", max_domains: 1, \
api: smtp2go, api_secret: out-api}
  single: {host: smtp.single.test, port: 2525, user: me@single.test, secret: single-pw, sender: me@single.test}
"""
STORE = "certificate: {volume: acme, file: le.json, domain: shop.test}"
ACME = INVENTORY.replace(STORE, "acme: {email: me@elsewhere.test, port: 881}")
SECRETS = {"out-pw": "Sesame:1", "single-pw": "Sesame2"}
LIVE = """== mailboxes
alerts@shop.test
mail@shop.test
== aliases
# a comment
@shop.test mail@shop.test
mail@shop.test mail@shop.test
@shop.example mail@shop.test

== routes
alerts@shop.test [smtp.single.test]:2525
@shop.test [smtp.out.test]:587
== end
"""
DNS = {
    ("MX", "shop.test"): ["10 mail.shop.test"],
    ("TXT", "shop.test"): ["unrelated", "v=spf1 a include:spf.out.test ~all"],
    ("TXT", "_dmarc.shop.test"): ["v=DMARC1; p=reject"],
    ("MX", "shop.example"): ["5 mail.shop.test"],
    ("TXT", "shop.example"): ["v=spf1 -all"],
    ("TXT", "_dmarc.shop.example"): ["v=DMARC1; p=none"],
    ("TXT", "idle.test"): ["v=spf1 -all"],
    ("TXT", "_dmarc.idle.test"): ["v=DMARC1; p=reject"],
    ("A", "mail.shop.test"): ["192.0.2.1"],
}


def sender(name, dkim=True, return_path=True):
    records = (f"s1._domainkey.{name}", "dkim.out.test"), (f"em1.{name}", "return.out.test")
    return mail_relay.Sender(dkim, return_path, *records)


class Inventory(unittest.TestCase):
    def test_parsed(self):
        inv = parse(INVENTORY)
        self.assertEqual(inv.mail["server"], "post")
        self.assertEqual(inv.mail["directory"], "/srv/mail")
        self.assertTrue(inv.has("post", "mail") and not inv.has("router", "mail"))
        self.assertEqual(mail_config.routes(inv), {"alerts@shop.test": "single", "@shop.test": "out"})
        self.assertEqual(mail_config.secret_names(inv), ["out-pw", "out-api", "single-pw"])

    def test_single_server(self):
        raw = "server: {host: one.test}\n" + INVENTORY.partition("parts: [mail]}\n")[2]
        inv = parse(raw)
        self.assertEqual(inv.mail["server"], "server")
        self.assertTrue(inv.has("server", "mail"))
        self.assertFalse(parse("server: {host: one.test}\ndomains: [{name: a.test}]").has("server", "mail"))

    def test_refused(self):
        for old, new, why in (
            ("parts: [mail]", "parts: [web]", "no server has the part mail"),
            (
                "  host: mail",
                "  server: router\n  host: mail",
                "line 10: server: no server router with the part mail",
            ),
            ("  relay: out", "  relay: typo", "line 11: relay: unknown relay typo"),
            ("relay: single}", "relay: typo}", "line 15: relay: unknown relay typo"),
            ("send-receive}", "send-receive, relay: typo}", "line 5: relay: unknown relay typo"),
            ("send-receive}", "send-receive, relay: single}", "single sends only as me@single.test"),
            ("mail: none}", "mail: send-receive}", "line 17: max_domains: 2 domains send through out"),
            ("mail: none}", "mail: maybe}", "line 7: mail: expected send-receive, receive-only, none"),
            ("mail: none}", "mail: none, relay: out}", "line 7: relay: only for a domain"),
            ("port: 587", "port: '587'", "port: expected a number"),
            ("port: 587", "port: true", "port: expected a number"),
            ("user: hub", "user: 'a:b'", "line 17: user"),
            (", api_secret: out-api", "", "api and api_secret go together"),
            ("api: smtp2go", "api: other", "api: expected smtp2go"),
            ("alerts@shop.test", "alerts", "line 15: address"),
            ("  warn_to: ops@elsewhere.test\n", "", "warn_to: required"),
            ("  " + STORE + "\n", "", "either acme"),
            (STORE, STORE + "\n  acme: {email: a@b.test}", "either acme"),
            (STORE, "acme: {email: x}", "email: expected a mail address"),
            (STORE, "acme: {email: a@b.test, port: 0}", "port: expected a number"),
            (STORE, "acme: {email: a@b.test, server: 'http://x'}", "server: expected an https URL"),
            ("volume: acme", "volume: '../x'", "volume: invalid value"),
            ("  relay: out", "  directory: /srv/../etc", "directory: expected an absolute path"),
            ("  relay: out", "  directory: /srv", "directory: expected an absolute path"),
        ):
            with self.subTest(new=new), self.assertRaisesRegex(ValueError, why):
                self.assertIn(old, INVENTORY)
                parse(INVENTORY.replace(old, new))
        head, _, tail = INVENTORY.partition("mail:\n  host")
        with self.assertRaisesRegex(ValueError, "relays: only with mail"):
            parse(head.replace(", parts: [mail]", ", parts: [web]") + tail[tail.index("relays:") :])
        with self.assertRaisesRegex(ValueError, "a server with mail needs the section mail"):
            parse(head)
        with self.assertRaisesRegex(ValueError, "line 5: mail: needs the section mail"):
            parse(head.replace("parts: [mail]", "parts: [web]"))

    def test_needs(self):
        found = cli.needs(parse(INVENTORY))
        self.assertEqual([p["port"] for p in found["servers"]["post"]["ports"]], [25, 465, 587, 993])
        self.assertEqual(found["servers"]["post"]["secrets"], ["out-pw", "out-api", "single-pw"])
        self.assertNotIn("secrets", found["servers"]["router"])
        mail = [(r["name"], r["type"], r.get("value")) for r in found["dns"] if r["part"] == "mail"]
        self.assertEqual(
            mail,
            [
                ("mail.shop.test", "A", None),
                ("shop.test", "MX", "10 mail.shop.test"),
                ("shop.test", "TXT", "v=spf1 include:spf.out.test ~all"),
                ("_dmarc.shop.test", "TXT", "v=DMARC1; p=none; rua=mailto:dmarc@shop.test"),
                ("shop.example", "MX", "10 mail.shop.test"),
                ("shop.example", "TXT", "v=spf1 -all"),
                ("_dmarc.shop.example", "TXT", "v=DMARC1; p=none; rua=mailto:dmarc@shop.example"),
                ("idle.test", "TXT", "v=spf1 -all"),
                ("_dmarc.idle.test", "TXT", "v=DMARC1; p=reject"),
            ],
        )

    def test_server_step(self):
        with (
            patch.object(cli, "session", return_value=contextlib.nullcontext("login")),
            patch.object(cli, "server_step", return_value=0) as step,
            patch.object(cli, "load", return_value=parse(INVENTORY)),
        ):
            options = argparse.Namespace(
                name="post", config="x", server_ref=None, port=None, identity=None, exit_on_decline=False
            )
            cli.install(options)
        self.assertEqual([s.name for s in step.call_args.args[1]], ["mail"])


class Files(unittest.TestCase):
    def setUp(self):
        self.inventory = parse(INVENTORY)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "file"
        self.options = argparse.Namespace(reinstall=None, secrets="given")

    def test_relay_files(self):
        files = {k: mail_config.effective(v) for k, v in mail_config.relay_files(self.inventory, SECRETS).items()}
        self.assertEqual(
            files,
            {
                "postfix-relaymap.cf": [
                    "alerts@shop.test [smtp.single.test]:2525",
                    "@shop.test [smtp.out.test]:587",
                ],
                "postfix-sasl-password.cf": [
                    "[smtp.out.test]:587 hub:Sesame:1",
                    "[smtp.single.test]:2525 me@single.test:Sesame2",
                ],
                "postfix-generic.cf": ["alerts@shop.test me@single.test"],
            },
        )

    def test_shared_relay(self):
        raw = INVENTORY.replace("name: other.test}", "name: other.test, mail: send-receive, relay: second}")
        raw += "  second: {host: smtp.out.test, port: 587, user: other, secret: other-pw}\n"
        for host in ("smtp.single.test, port: 2525", "smtp.out.test, port: 587"):
            with self.subTest(host=host):
                inv = parse(raw.replace("smtp.single.test, port: 2525", host))
                text = mail_config.relay_files(inv, {**SECRETS, "other-pw": "third"})[mail_config.SASL]
                self.assertEqual(
                    mail_config.effective(text),
                    [
                        "alerts@shop.test me@single.test:Sesame2",
                        "@other.test other:third",
                        "@shop.test hub:Sesame:1",
                    ],
                )
                self.assertEqual(mail_config.redact(text), mail_config.relay_files(inv, None)[mail_config.SASL])

    def test_redact(self):
        name = "postfix-sasl-password.cf"
        text = mail_config.relay_files(self.inventory, SECRETS)[name]
        self.assertEqual(mail_config.redact(text), mail_config.relay_files(self.inventory, None)[name])

    def test_compose(self):
        text = mail_config.compose_file(self.inventory, "eth7", ["a\n"])
        self.assertNotIn("__", text)
        for part in ('OVERRIDE_HOSTNAME: "mail.shop.test"', '"eth7"', "- /srv/mail/config/:", "subpath: le.json"):
            self.assertIn(part, text)
        self.assertEqual(mail_config.compose_file(self.inventory, "eth7", ["# x\na\n"]), text)
        self.assertNotEqual(mail_config.compose_file(self.inventory, "eth7", ["b\n"]), text)
        self.assertNotIn("/certs/", text)
        self.assertNotIn("#[", text)
        text = mail_config.compose_file(parse(ACME), "eth7", ["a\n"])
        self.assertNotIn("#[", text)
        self.assertNotIn("edge", text)
        self.assertIn("- /srv/mail/certs/live/:/etc/letsencrypt/live/:ro", text)
        self.assertIn('SSL_DOMAIN: "mail.shop.test"', text)

    def plan(self, old, new, known=None, **file):
        """(to write, kept, printed)"""
        self.path.write_bytes(old.encode())
        record = mail_hub.Record("/x", "a@b.test", {}, {str(self.path): mail_hub.digest(known)}) if known else None
        with contextlib.redirect_stdout(io.StringIO()) as out:
            write, kept = mail_hub.plan({self.path: mail_hub.File(new, **file)}, record, self.options)
        return bool(write), bool(kept), out.getvalue()

    def test_plan(self):
        self.assertEqual(self.plan("a\n", "a\n"), (False, False, ""))
        write, kept, out = self.plan("# old\na\n", "# new\n\na\n")
        self.assertEqual((write, kept), (True, False))
        self.assertIn("only comments change", out)
        self.assertEqual(self.plan("a\n", "b\n")[:2], (False, True))
        self.assertEqual(self.plan("a\n", "a\nb\n")[:2], (True, False))  # a takeover that loses nothing
        self.assertEqual(self.plan("a\n", "a\nb\n", known="a\nb\n")[:2], (False, True))  # b was taken out
        self.assertEqual(self.plan("a\n", "b\n", known="a\n")[:2], (True, False))
        self.assertEqual(self.plan("a\n", "b\n", known="z\n")[:2], (False, True))
        for names in ([], ["file"]):
            self.options.reinstall = names
            self.assertEqual(self.plan("a\n", "b\n")[:2], (True, False))
        self.options.reinstall = ["typo"]
        with self.assertRaisesRegex(ValueError, "no file typo"):
            self.plan("a\n", "b\n")

    def test_plan_hides_passwords(self):
        write, _, out = self.plan("[r]:1 u:first\n", "[r]:1 u:second\n", secret=True)
        self.assertTrue(write)
        self.assertIn("a password changed", out)
        kept, printed = self.plan("[r]:1 u:first\n[x]:1 u:third\n", "[r]:1 u:second\n", secret=True)[1:]
        self.assertTrue(kept)
        for text in (out, printed):
            for word in ("first", "second", "third"):
                self.assertNotIn(word, text)
        self.options.secrets = None
        self.assertEqual(self.plan("[r]:1 u:first\n", "[r]:1 u:(hidden)\n", secret=True), (False, False, ""))

    def test_status_record(self):
        inv = parse(ACME)
        record = mail_hub.proposed_record(inv, {}, [], None)
        options = argparse.Namespace(config="x", secrets=None, reinstall=None)

        def status():
            with (
                patch.object(mail_hub, "load", return_value=inv),
                patch.object(mail_hub, "read_record", return_value=record),
                patch.object(mail_hub, "wanted_files", return_value={}),
                patch.object(mail_hub, "certificates_to_do", return_value=False),
                patch.object(mail_hub, "state", return_value="running"),
                patch.object(mail_hub, "read_lists", return_value=mail_check.read_live(LIVE)),
                patch.object(mail_hub, "docker", return_value="empty"),
                patch.object(mail_hub.subprocess, "run", return_value=argparse.Namespace(stdout="active")),
                patch.object(mail_hub.Record, "save") as save,
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                code = mail_hub.status(options)
            save.assert_not_called()
            return code, out.getvalue()

        self.assertEqual(status()[0], 0)
        for field, old in (
            ("directory", "/old/mail"),
            ("warn_to", "old@elsewhere.test"),
            ("acme.port", 80),
            ("acme.email", "old@elsewhere.test"),
            ("acme.server", "https://ca"),
            ("routes", {}),
            ("certs", {}),
            ("files", {"old.cf": "digest"}),
        ):
            change = (
                patch.dict(record.acme, {field[5:]: old})
                if field.startswith("acme.")
                else patch.object(record, field, old)
            )
            with self.subTest(field=field), change:
                code, output = status()
                self.assertEqual(code, 1, output)
                self.assertIn("old.cf" if field == "files" else field, output)
        self.assertEqual(status()[0], 0)

    def test_secrets(self):
        self.path.write_text("a: one\nb: ''\nc: 12\nd: 'two words'\nother: [\n", "utf-8")
        if os.name == "posix":
            with self.assertRaisesRegex(ValueError, "must be private"):
                mail_config.read_secrets(str(self.path), ["a"])
        self.path.chmod(0o600)
        with self.assertRaises(ValueError) as error:
            mail_config.read_secrets(str(self.path), ["a"])
        self.assertRegex(str(error.exception), "isn't valid YAML near line 6$")
        self.path.write_text("a: one\nb: ''\nc: 12\nd: 'two words'\n", "utf-8")
        self.assertEqual(mail_config.read_secrets(str(self.path), ["a"]), {"a": "one"})
        for name in ("b", "c", "d", "missing"):
            with self.assertRaises(ValueError) as error:
                mail_config.read_secrets(str(self.path), [name])
            self.assertIn(name, str(error.exception))
            self.assertNotRegex(str(error.exception), "12|two")


class Check(unittest.TestCase):
    def setUp(self):
        self.live, self.dns, self.inventory = LIVE, dict(DNS), INVENTORY
        self.certificates = {"mail.shop.test": mail_certs.Shown([], 50)}
        self.domains = {"shop.test": sender("shop.test")}
        self.usage = mail_relay.Usage(3, 1000, "2027-01-15")

    def check(self, *names, secrets=True):
        """(exit code, text)"""

        def dig(kind, name, resolver):
            answer = self.dns.get((kind, name), [])
            if isinstance(answer, Exception):
                raise answer
            return answer

        client = unittest.mock.Mock()
        client.domains.return_value, client.usage.return_value = self.domains, self.usage
        if isinstance(self.usage, Exception):
            client.usage.side_effect = self.usage
        with (
            patch.object(mail_check, "dig", dig),
            patch.dict(mail_relay.CLIENTS, smtp2go=lambda key: client),
        ):
            live = mail_check.read_live(self.live)
            live.certificates = self.certificates
            values = {"out-api": "key"} if secrets else None
            reports = mail_check.check(parse(self.inventory), live, list(names), values)
        self.asked = client.domains.called
        return max(r.code for r in reports), "\n".join(line for r in reports for line in r.lines)

    def differs(self, text, *names, code=1):
        found, out = self.check(*names)
        self.assertEqual(found, code, out)
        self.assertIn(text, out)

    def test_all_well(self):
        code, out = self.check()
        self.assertEqual(code, 0, out)
        for text in (
            "shop.test: send-receive",
            "catch-all @shop.example goes to mail@shop.test",
            "mailboxes of its primary domain",
            "out verified DKIM",
            "1 of 1 sender domains",
            "3 of 1000 messages used, until 2027-01-15",
            "no mailbox or alias at the hub",
            "alerts@shop.test sends through [smtp.single.test]:2525",
        ):
            self.assertIn(text, out)
        self.assertNotIn("other.test", out)
        self.assertEqual(self.check("shop.example")[0], 0)
        self.assertFalse(self.asked)
        with self.assertRaisesRegex(ValueError, "unknown domain"):
            self.check("typo.test")

    def test_mailboxes(self):
        self.live = LIVE.replace("@shop.test mail@shop.test\nmail@", "mail@", 1)
        self.differs("dmarc@shop.test goes to no mailbox", "shop.test")
        self.live = self.live.replace(
            "== aliases\n", "== aliases\ndmarc@shop.test mail@shop.test\npostmaster@shop.test dmarc@shop.test\n"
        )
        self.assertEqual(self.check("shop.test")[0], 0)
        self.live = LIVE.replace("@shop.example mail@shop.test", "@shop.example a@shop.example")
        self.differs("goes to no mailbox", "shop.example")  # a loop
        self.live = LIVE.replace("== mailboxes\n", "== mailboxes\nold@idle.test\n")
        self.differs("the hub has old@idle.test", "idle.test")
        self.live = LIVE.replace("== mailboxes\nalerts@shop.test\n", "== mailboxes\n")
        self.differs("no mailbox alerts@shop.test")

    def test_outside_aliases(self):
        self.live = LIVE.replace("== aliases", "== aliases\ninfo@shop.test mail@shop.test,me@away.test")
        self.differs("info@shop.test -> me@away.test", "shop.test")
        self.assertEqual(self.check("shop.example")[0], 0)
        self.live = LIVE.replace("@shop.example mail@shop.test", "@shop.example me@away.test")
        self.differs("@shop.example -> me@away.test")
        self.live = LIVE.replace("== aliases", "== aliases\ninfo@shop.test me@shop.example")
        self.assertEqual(self.check()[0], 0)

    def test_alias_targets(self):
        record = mail_hub.Record("/x", "ops@elsewhere.test", {})
        options = argparse.Namespace(do="add", alias="info@shop.test", address="me@away.test")
        aliases = {"@shop.example": ["mail@shop.test"], "old@shop.test": ["me@away.test"]}
        with (
            patch.object(mail_hub, "installed", return_value=record),
            patch.object(mail_hub, "mailboxes", return_value=["mail@shop.test"]),
            patch.object(mail_hub, "aliases", return_value=aliases),
            patch.object(mail_hub, "setup") as setup,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(ValueError, "me@away.test.*outside"):
                mail_hub.alias(options)
            setup.assert_not_called()
            for target in ("mail@shop.test", "me@shop.example"):
                options.address = target
                self.assertEqual(mail_hub.alias(options), 0)
                setup.assert_called_with("/x", "alias", "add", options.alias, target)
            options.do, options.alias, options.address = "delete", "old@shop.test", "me@away.test"
            self.assertEqual(mail_hub.alias(options), 0)
            setup.assert_called_with("/x", "alias", "del", options.alias, options.address)

    def test_copy_of_a_mailbox(self):
        """An alias on a mailbox adds a target to its own line, and the mailbox stays in it."""
        record = mail_hub.Record("/x", "ops@elsewhere.test", {})
        lines = {
            "alerts@shop.test": ["alerts@shop.test"],
            "mail@shop.test": ["mail@shop.test"],
            "@shop.test": ["mail@shop.test"],
            "info@shop.test": ["alerts@shop.test"],
        }

        def run(do, alias, address):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                mail_hub.alias(argparse.Namespace(do=do, alias=alias, address=address))
            return out.getvalue()

        with (
            patch.object(mail_hub, "installed", return_value=record),
            patch.object(mail_hub, "mailboxes", return_value=["alerts@shop.test", "mail@shop.test"]),
            patch.object(mail_hub, "aliases", side_effect=lambda _: {k: list(v) for k, v in lines.items()}),
            patch.object(mail_hub, "add_copy") as copy,
            patch.object(mail_hub, "setup") as setup,
        ):
            out = run("add", "alerts@shop.test", "mail@shop.test")
            self.assertIn("mail@shop.test can now send as alerts@shop.test too", out)
            self.assertIn("alerts@shop.test -> alerts@shop.test, mail@shop.test", out)
            copy.assert_called_once_with("/x", "alerts@shop.test", "mail@shop.test")
            setup.assert_not_called()
            lines["alerts@shop.test"].append("mail@shop.test")
            for alias, address, why in (
                ("mail@shop.test", "alerts@shop.test", "loop"),
                ("mail@shop.test", "info@shop.test", "loop"),  # through another alias
                ("mail@shop.test", "nobody@shop.test", "loop"),  # through the catch-all
                ("mail@shop.test", "mail@shop.test", "itself"),
                ("alerts@shop.test", "me@away.test", "outside"),
                ("alerts@shop.test", "mail@shop.test", "already"),
            ):
                with self.subTest(alias=alias, address=address), self.assertRaisesRegex(ValueError, why):
                    run("add", alias, address)
            copy.assert_called_once()
            run("delete", "alerts@shop.test", "mail@shop.test")
            setup.assert_called_once_with("/x", "alias", "del", "alerts@shop.test", "mail@shop.test")
            with self.assertRaisesRegex(ValueError, "keeps its mail out of a catch-all"):
                run("delete", "alerts@shop.test", "alerts@shop.test")
            setup.reset_mock()
            with patch.object(mail_hub, "confirm"), contextlib.redirect_stdout(io.StringIO()):
                mail_hub.delete_mailbox("/x", "alerts@shop.test", False)
            self.assertEqual(
                [call.args[1:] for call in setup.call_args_list],
                [
                    ("alias", "del", "alerts@shop.test", "mail@shop.test"),
                    ("email", "del", "-n", "alerts@shop.test"),
                ],
            )

    def test_alias_delete_and_del(self):
        lines = {"alerts@shop.test": ["alerts@shop.test", "mail@shop.test", "reader@shop.test"]}
        for word in ("delete", "del"):

            def run(target, word=word):
                command = ["site-hosting", "mail", "alias", word, "alerts@shop.test", target]
                with patch("sys.argv", command), contextlib.redirect_stdout(io.StringIO()):
                    return cli.run()

            with (
                self.subTest(word),
                patch.object(mail_hub, "installed", return_value=mail_hub.Record("/x", "ops@elsewhere.test", {})),
                patch.object(mail_hub, "aliases", side_effect=lambda _: {k: list(v) for k, v in lines.items()}),
                patch.object(mail_hub, "mailboxes", return_value=["alerts@shop.test"]),
                patch.object(mail_hub, "setup") as setup,
            ):
                self.assertEqual(run("reader@shop.test"), 0)
                setup.assert_called_once_with("/x", "alias", "del", "alerts@shop.test", "reader@shop.test")
                with self.assertRaisesRegex(ValueError, "keeps its mail out of a catch-all"):
                    run("alerts@shop.test")
                setup.assert_called_once()

    def test_loops(self):
        """Tags and the catch-all, as Postfix in docker-mailserver 17.0.0 follows them."""
        boxes = {"alerts@a.test", "reader@a.test", "third@a.test"}
        own = {box: [box] for box in boxes}
        copy = {"alerts@a.test": ["alerts@a.test", "reader@a.test"]}
        tagged = {"reader@a.test": ["reader@a.test", "alerts+tag@a.test"]}

        def follow(address, **lines):
            way = mail_check.follow(address, boxes, {**own, **lines})
            return "loop" if way.fails else (sorted(way.seen), way.lost)

        self.assertEqual(follow("alerts+x@a.test", **copy), (["alerts+x@a.test", "reader+x@a.test"], []))
        self.assertEqual(follow("alerts@a.test", **copy, **tagged), "loop")
        explicit = {"alerts+tag@a.test": ["third@a.test"]}
        self.assertNotEqual(follow("alerts@a.test", **copy, **tagged, **explicit), "loop")
        self.assertEqual(follow("nobody+x@a.test")[1], ["nobody+x@a.test"])
        catch_all = {"@a.test": ["third@a.test"]}
        self.assertEqual(follow("nobody+x@a.test", **catch_all), (["nobody+x@a.test", "third@a.test"], []))
        closed = {
            "@a.test": ["third@a.test", "alerts@a.test"],
            "alerts@a.test": ["alerts@a.test", "nobody@a.test"],
        }
        # The mailbox's own line ends this one, so Postfix delivers. The command below still refuses to make it.
        self.assertEqual(
            follow("nobody@a.test", **closed), (["alerts@a.test", "nobody@a.test", "third@a.test"], [])
        )
        # Two ways round: only the second passes no mailbox's line. (Postfix gives up here too.)
        two = {
            "x@a.test": ["y@a.test", "alerts@a.test"],
            "y@a.test": ["x@a.test"],
            "alerts@a.test": ["alerts@a.test", "y@a.test"],
        }
        self.assertEqual(follow("x@a.test", **two), "loop")
        around = {"x@a.test": ["y@a.test"], "y@a.test": ["x@a.test", "third@a.test"]}
        self.assertEqual(follow("x@a.test", **around), "loop")

        def change(alias, address, lines, do="add"):
            with (
                patch.object(mail_hub, "installed", return_value=mail_hub.Record("/x", "ops@elsewhere.test", {})),
                patch.object(mail_hub, "mailboxes", return_value=sorted(boxes)),
                patch.object(mail_hub, "aliases", return_value={k: list(v) for k, v in {**own, **lines}.items()}),
                patch.object(mail_hub, "add_copy") as copied,
                patch.object(mail_hub, "setup") as setup,
                patch.object(mail_hub, "confirm"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                try:
                    if do == "delete mailbox":
                        mail_hub.delete_mailbox("/x", alias, False)
                    else:
                        mail_hub.alias(argparse.Namespace(do=do, alias=alias, address=address))
                except ValueError as error:
                    self.assertFalse(copied.called or setup.called)
                    return str(error)
                return copied.called + setup.called

        self.assertRegex(
            change("reader@a.test", "alerts+tag@a.test", copy), "mail to alerts\\+anything@a.test, .*loop"
        )
        # The line of alerts+tag doesn't take alerts+other, whose copy comes back with one more tag each time.
        self.assertEqual(follow("alerts+other@a.test", **copy, **tagged, **explicit), "loop")
        self.assertRegex(
            change("reader@a.test", "alerts+tag@a.test", {**copy, **explicit}),
            "mail to alerts\\+anything@a.test, reader\\+anything@a.test would",
        )
        self.assertEqual(change("reader@a.test", "alerts+tag@a.test", explicit), 1)  # alerts has no copy: safe
        self.assertEqual(change("alerts+tag@a.test", "third@a.test", copy), 1)
        # From before this check: the tagged line keeps plain mail out of the loop, so the copy has to go first.
        three = {**copy, **tagged, **explicit}
        self.assertRegex(
            change("alerts+tag@a.test", "third@a.test", three, "delete"),
            "mail to alerts\\+tag@a.test, alerts@a.test, reader@a.test would",
        )
        self.assertEqual(change("reader@a.test", "alerts+tag@a.test", three, "delete"), 1)
        self.assertEqual(change("alerts+tag@a.test", "third@a.test", {**copy, **explicit}, "delete"), 1)
        # Without its mailbox, the tagged address falls to the catch-all.
        falls = {"info@a.test": ["alerts+tag@a.test"], "@a.test": ["info@a.test"]}
        self.assertRegex(change("alerts@a.test", None, falls, "delete mailbox"), "loop")
        self.assertEqual(change("reader@a.test", None, falls, "delete mailbox"), 1)
        open_end = {**catch_all, "alerts@a.test": ["alerts@a.test", "nobody@a.test"]}
        self.assertRegex(change("@a.test", "alerts@a.test", open_end), "loop")
        self.assertEqual(change("@a.test", "reader@a.test", open_end), 1)
        # A circle that Postfix leaves, since third is in its own line. One more copy, and it never ends.
        circle = {
            "@a.test": ["third@a.test"],
            "third@a.test": ["third@a.test", "reader@a.test"],
            "reader@a.test": ["reader@a.test", "info@a.test"],
        }
        for start in ("third@a.test", "unlisted@a.test"):
            self.assertNotEqual(follow(start, **circle), "loop")
        text = change("reader@a.test", "third+tag@a.test", circle)
        self.assertRegex(text, "after this, mail to .*, third@a.test would go round in a loop and not arrive")
        for alias, address in (("reader@a.test", "info@a.test"), ("third@a.test", "reader@a.test")):
            self.assertEqual(change(alias, address, circle, "delete"), 1)
        self.assertTrue(change("reader@a.test", None, circle, "delete mailbox"))
        self.assertEqual(change("alerts@a.test", "reader@a.test", {"@a.test": ["third@a.test"]}), 1)
        # Both reach the circle of third and the catch-all already. That doesn't hide the way back that a copy adds.
        reached = {
            "@a.test": ["third@a.test"],
            "third@a.test": ["third@a.test", "info@a.test"],
            "reader@a.test": ["reader@a.test", "third@a.test"],
        }
        text = "mail to third@a.test would go round in a loop, since reader@a.test leads back to it"
        self.assertEqual(change("third@a.test", "reader@a.test", reached), text)
        self.assertEqual(change("alerts@a.test", "third@a.test", reached), 1)  # leads into the circle, not back
        for alias, address in (("reader@a.test", "third@a.test"), ("third@a.test", "info@a.test")):
            self.assertEqual(change(alias, address, reached, "delete"), 1)
        # Nor does a loop that never ends: alerts and its tagged copy, from before these checks.
        endless = {"alerts@a.test": ["alerts@a.test", "alerts+tag@a.test"]}
        into = {
            "third@a.test": ["third@a.test", "alerts@a.test", "reader@a.test"],
            "reader@a.test": ["reader@a.test", "alerts@a.test"],
        }
        self.assertEqual(follow("reader@a.test", **endless, **into), "loop")
        self.assertRegex(
            change("reader@a.test", "third@a.test", {**endless, **into}), "since third@a.test leads back"
        )
        # A way back that only one tag takes, which gets its line as it grows.
        grown = {"third+a+b@a.test": ["reader+b@a.test"]}
        self.assertRegex(change("reader@a.test", "third+a@a.test", grown), "mail to reader\\+b@a.test would")
        # A loop that was there before doesn't stop an alias that has nothing to do with it.
        self.assertEqual(change("info@a.test", "third@a.test", closed), 1)

    def test_check_sees_a_copy(self):
        own = "mail@shop.test mail@shop.test"
        self.live = LIVE.replace(own, own + "\nalerts@shop.test alerts@shop.test,mail@shop.test")
        self.assertEqual(self.check()[0], 0)

    def test_routes(self):
        self.live = LIVE.replace("@shop.test [smtp.out.test]:587\n", "")
        self.differs("@shop.test sends through no relay, not [smtp.out.test]:587", "shop.test")
        self.live = LIVE.replace("== end", "@shop.example [x.test]:1\nold@shop.test [x.test]:1\n== end")
        self.differs("@shop.example sends through [x.test]:1, not none", "shop.example")
        self.differs("old@shop.test sends through [x.test]:1, not none")

    def test_dns(self):
        for key, value, text in (
            (("MX", "shop.test"), [], "DNS shop.test MX: none. Wanted: 10 mail.shop.test"),
            (("MX", "shop.test"), ["10 mail.shop.test", "20 b.test"], "MX: 10 mail.shop.test; 20 b.test. Wanted"),
            (("TXT", "shop.test"), ["v=spf1 -all"], "TXT: v=spf1 -all. Wanted: v=spf1 include:spf.out.test ~all"),
            (("TXT", "shop.test"), ["v=spf1 -all", "v=spf1 a"], "DIFF  DNS shop.test TXT"),
            (("TXT", "_dmarc.shop.test"), ["v=DMARC12"], "DNS _dmarc.shop.test TXT: none"),
        ):
            with self.subTest(text=text), patch.dict(self.dns, {key: value}):
                self.differs(text, "shop.test")
        self.dns["MX", "idle.test"] = ["10 mail.shop.test"]
        self.differs("MX names the hub", "idle.test")
        self.dns["MX", "shop.test"] = mail_check.LookupFailed("no answer")
        self.differs("DNS shop.test MX: no answer", "shop.test", code=2)

    def test_certificates(self):
        self.assertIn("certificate for mail.shop.test: 50 days left", self.check()[1])
        self.certificates = {"mail.shop.test": mail_certs.Shown(["port 993's certificate has EXPIRED"], -1)}
        self.differs("certificate for mail.shop.test: port 993's certificate has EXPIRED")
        self.inventory = ACME
        self.certificates = {f"{n}.shop.test": mail_certs.Shown([], 50) for n in ("mail", "imap", "smtp")}
        self.dns["A", "imap.shop.test"] = ["192.0.2.1"]
        self.differs("DNS smtp.shop.test A: none. Wanted: the hub's address", "shop.test")
        self.dns["A", "smtp.shop.test"] = ["192.0.2.1"]
        code, out = self.check("shop.test")
        self.assertEqual(code, 0, out)
        self.assertIn("certificate for imap.shop.test, smtp.shop.test: 50 days left", out)
        self.dns["A", "smtp.shop.test"] = ["192.0.2.9"]
        self.differs("DNS smtp.shop.test A: 192.0.2.9. Wanted", "shop.test")

    def test_relay(self):
        self.domains = {"shop.test": sender("shop.test", dkim=False)}
        self.differs("DNS needs s1._domainkey.shop.test CNAME dkim.out.test", "shop.test")
        self.dns["CNAME", "s1._domainkey.shop.test"] = ["dkim.out.test"]
        self.differs("DNS has the record, so let the relay verify it", "shop.test")
        self.domains = {"idle.test": sender("idle.test"), "other.test": sender("other.test")}
        self.differs("out doesn't have the domain")
        self.differs("holds a sender slot at out")
        self.differs("2 of 1 sender domains in use")
        self.domains = {"shop.test": sender("shop.test")}
        self.usage = mail_relay.Usage(1000, 1000, "2027-01-15")
        self.differs("1000 of 1000 messages used")

    def test_check_reads_only_used_api_secrets(self):
        raw = INVENTORY.replace(
            "sender: me@single.test", "sender: me@single.test, api: smtp2go, api_secret: single-api"
        )
        raw += "  spare: {host: spare.test, port: 587, user: s, secret: pw, api: smtp2go, api_secret: spare-api}\n"
        options = argparse.Namespace(config="x", resolver="x", secrets="keys")
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(mail_hub, "load", return_value=parse(raw)),
            patch.object(mail_hub, "read_lists", return_value=mail_check.read_live(LIVE)),
            patch.object(mail_hub, "shown_certificates", return_value=self.certificates),
            patch.object(mail_check, "check", return_value=[mail_check.Report()]) as check,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            path = Path(tmp) / "keys"
            options.secrets = str(path)
            for domains, keys in (
                ([], ["out-api", "single-api"]),
                (["shop.test"], ["out-api"]),
                (["shop.example"], []),
            ):
                with self.subTest(domains=domains):
                    options.domains = domains
                    path.write_text("".join(f"{key}: value\n" for key in keys), "utf-8")
                    path.chmod(0o600)
                    self.assertEqual(mail_hub.check(options), 0)
                    self.assertEqual(check.call_args.args[3], dict.fromkeys(keys, "value"))
            options.domains = ["shop.test"]
            path.write_text("spare-api: unused", "utf-8")
            with self.assertRaisesRegex(ValueError, "out-api is missing"):
                mail_hub.check(options)

    def test_relay_not_asked(self):
        code, out = self.check(secrets=False)
        self.assertEqual(code, 2)
        self.assertIn("that needs --secrets", out)
        self.usage = mail_relay.RelayError("no permission")
        self.differs("not asked: no permission", code=2)

    def test_cut_off_lists(self):
        for text in ("", LIVE.replace("== end\n", ""), "mail@shop.test\n" + LIVE):
            with self.assertRaises(ValueError):
                mail_check.read_live(text)


def when(days):
    return (datetime.now(timezone.utc) + timedelta(days=days, minutes=1)).strftime("%b %d %H:%M:%S %Y GMT")


class Certificates(unittest.TestCase):
    WANTED = {"mail.shop.test": ["mail.shop.test"], "shop.test": ["imap.shop.test", "smtp.shop.test"]}

    def test_names(self):
        self.assertEqual(mail_config.certificates(parse(INVENTORY)), {"mail.shop.test": ["mail.shop.test"]})
        names = ["imap.shop.test", "smtp.shop.test"]  # mail. is the hub's own
        self.assertEqual(
            mail_config.certificates(parse(ACME)), {"mail.shop.test": ["mail.shop.test"], "shop.test": names}
        )

        other = parse(ACME.replace("  - {name: other.test}", "  - {name: other.test, mail: receive-only}"))
        names = ["imap.other.test", "mail.other.test", "smtp.other.test"]
        self.assertEqual(mail_config.certificates(other)["other.test"], names)

    def test_record(self):
        acme = dict(parse(ACME).mail["acme"])
        record = mail_hub.Record("/x", "a@b.test", {}, certs=self.WANTED, acme=acme)
        with tempfile.TemporaryDirectory() as tmp, patch.object(mail_hub, "RECORD", Path(tmp) / "mail.json"):
            record.save()
            self.assertEqual(mail_hub.read_record(), record)

    def test_privileged_port(self):
        self.assertEqual(parse(ACME.replace("881", "1023")).mail["acme"]["port"], 1023)
        for port in ("1024", "8402", "true", "'881'"):
            with self.subTest(port=port), self.assertRaisesRegex(ValueError, "line 13: port: .*reserved for root"):
                parse(ACME.replace("881", port))

    def test_needs(self):
        found = cli.needs(parse(ACME))
        self.assertEqual(found["servers"]["post"]["ports"][-1]["from"], "edge")
        addresses = [r["name"] for r in found["dns"] if r["part"] == "mail" and r["type"] == "A"]
        self.assertEqual(addresses, ["mail.shop.test", "imap.shop.test", "smtp.shop.test"])
        found = cli.needs(parse(ACME.replace(", port: 881", "")))
        port = {"port": 80, "protocol": "tcp", "from": "any", "part": "mail"}
        self.assertEqual(found["servers"]["post"]["ports"][-1], port)

    def certificate(self, names, left=80.0, lifetime=90.0, server="https://ca"):
        return mail_certs.Certificate(set(names), left, lifetime, "d", server)

    def obtain(self, old, renew=False):
        """What certbot is asked to do."""
        acme = {"email": "me@elsewhere.test", "port": 881, "server": "https://ca"}
        with patch.object(mail_certs, "read", return_value=old), patch.object(mail_certs, "certbot") as run:
            mail_certs.obtain(Path("/x"), acme, "a", ["a", "b"], renew)
        return run.call_args.args if run.called else None

    def test_old_port_in_record(self):
        with patch.object(mail_certs, "certbot") as run:
            reason = mail_certs.obtain(Path("/x"), {"port": 8402}, "a", ["a"], True)
        run.assert_not_called()
        self.assertIn("mail install", reason)

    def test_obtain(self):
        self.assertIsNone(self.obtain(self.certificate("ab")))
        for old, renew in (
            (None, False),
            (self.certificate("a"), False),
            (self.certificate("abc"), False),
            (self.certificate("ab", left=29), False),
            (self.certificate("ab"), True),
        ):
            with self.subTest(old=old):
                self.assertIn("--keep-until-expiring", self.obtain(old, renew))
        self.assertIn("--force-renewal", self.obtain(self.certificate("ab", server="https://staging")))

    def test_one_failure_leaves_the_others(self):
        def obtain(folder, acme, name, names, renew):
            return "no DNS record" if name == "shop.test" else ""

        with (
            patch.object(mail_certs, "obtain", obtain),
            patch.object(mail_certs, "read", return_value=self.certificate(["mail.shop.test"])),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            wanted = dict(reversed(self.WANTED.items()))
            self.assertEqual(
                mail_certs.obtain_all(Path("/x"), {}, wanted, True), (False, {"shop.test": "no DNS record"})
            )

    def test_lists(self):
        found = {"mail.shop.test": self.certificate(["mail.shop.test"]), "shop.test": None}
        with patch.object(mail_certs, "read", lambda folder, name: found[name]):
            lists = mail_certs.lists(Path("/x"), self.WANTED)
            self.assertEqual(len(mail_config.effective(lists["postfix-sni.cf"])), 1)
            found["shop.test"] = self.certificate(["imap.shop.test"])  # smtp isn't in it yet
            lists = mail_certs.lists(Path("/x"), self.WANTED)
        live = "/etc/letsencrypt/live/shop.test"
        self.assertIn(f"imap.shop.test {live}/privkey.pem {live}/fullchain.pem\n", lists["postfix-sni.cf"])
        self.assertIn("local_name imap.shop.test {", lists["dovecot-sni.cf"])
        self.assertNotIn("smtp.shop.test", "".join(lists.values()))

    def shown(self, *rows, own=True):
        text = "\n".join([f"file|shop.test||F1|{when(-10)}|{when(80)}", *rows, "end"])
        return mail_certs.read_shown(text, {"shop.test": ["imap.shop.test"]}, own)["imap.shop.test"]

    def test_shown(self):
        def row(has="yes", port=993, fingerprint="F1", start=-10, end=80):
            return f"{has}|imap.shop.test|{port}|{fingerprint}|{when(start)}|{when(end)}"

        good = self.shown(row(), row(port=465, end=60))
        self.assertEqual((good.problems, int(good.left)), ([], 60))
        for rows, why in (
            ([row(), "none|imap.shop.test|465"], "port 465 shows no certificate"),
            ([row(has="no")], "without this name"),
            ([row(fingerprint="F2")], "another certificate than the one in the hub's folder"),
            ([row(start=-70, end=20)], "has 20 days left"),
            ([row(start=-91, end=-1)], "has EXPIRED"),
            ([], "not checked"),
        ):
            with self.subTest(why=why):
                self.assertIn(why, "; ".join(self.shown(*rows).problems))
        self.assertEqual(self.shown(row(start=-29, end=16)).problems, [])  # of 45 days
        self.assertEqual(self.shown(row(fingerprint="F2"), own=False).problems, [])
        with self.assertRaises(ValueError):
            mail_certs.read_shown("", {}, True)

    def test_stale(self):
        for has in ("yes", "no"):
            row = f"{has}|imap.shop.test|993|F2|{when(-10)}|{when(80)}"
            self.assertTrue(self.shown(row).stale)
            self.assertFalse(self.shown(row, own=False).stale)
            self.assertFalse(self.shown(row.replace("F2", "F1")).stale)

    def renew(self, first, after, changed=False, error=None):
        record = mail_hub.Record(
            "/x", "ops@elsewhere.test", {"@shop.test": "one"}, certs=self.WANTED, acme={"port": 80}
        )
        probes = 0

        def probe(*args):
            nonlocal probes
            probes += 1
            return {"imap.shop.test": first if probes == 1 else after}

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(mail_hub, "STATE", Path(tmp)),
            patch.object(mail_hub, "installed", return_value=record),
            patch.object(os, "geteuid", return_value=0, create=True),
            patch.object(mail_certs, "obtain_all", return_value=(changed, {})),
            patch.object(mail_certs, "write_lists", return_value=False),
            patch.object(mail_certs, "delete_others"),
            patch.object(mail_hub, "running", return_value=True),
            patch.object(mail_hub, "wait_healthy"),
            patch.object(mail_hub.time, "sleep"),
            patch.object(mail_hub, "shown_certificates", probe),
            patch.object(mail_hub, "reload_certificates", side_effect=error) as reload,
            patch.object(mail_hub, "warn") as warn,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = mail_hub.certs(argparse.Namespace(warn=True))
        return code, probes, reload.call_count, warn.call_args.args[-1] if warn.called else ""

    def test_recover_reload(self):
        good = mail_certs.Shown([], 80)
        stale = mail_certs.Shown(["old certificate"], 30, stale=True)
        self.assertEqual(self.renew(good, good), (0, 1, 0, ""))
        self.assertEqual(self.renew(good, good, changed=True), (0, 1, 1, ""))
        self.assertEqual(self.renew(stale, good), (0, 2, 1, ""))
        for changed in (True, False):
            code, _, count, message = self.renew(stale, stale, changed)
            self.assertEqual((code, count), (1, 1))
            self.assertIn("old certificate", message)
            code, _, count, message = self.renew(stale, good, changed, ValueError("postfix failed"))
            self.assertEqual((code, count), (1, 1))
            self.assertIn("reload failed: postfix failed", message)

    def test_warning(self):
        record = mail_hub.Record("/x", "ops@elsewhere.test", {"alerts@a.test": "one"})
        sender, text = mail_hub.certificate_warning(record, ["imap.a.test: x\r\nBcc: z"])
        self.assertEqual(sender, "alerts@a.test")
        self.assertIn("imap.a.test: x??Bcc: z\n", text)


class Smtp2go(unittest.TestCase):
    def ask(self, body, status=200):
        def answer(request, timeout):
            self.assertNotIn("secret-key", request.full_url)
            if status != 200:
                raise mail_relay.urllib.error.HTTPError("u", status, "m", {}, io.BytesIO(body))
            return io.BytesIO(body)

        with patch.object(mail_relay.urllib.request, "urlopen", answer):
            client = mail_relay.Smtp2go("secret-key")
            return client.domains()

    def test_domains(self):
        row = dict(fulldomain="Shop.test", dkim_verified=True, rpath_verified=False)
        row |= dict(
            dkim_selector="s1", dkim_value="dkim.out.test", rpath_selector="em1", rpath_value="return.out.test"
        )
        body = json.dumps({"data": {"domains": [{"domain": row, "trackers": []}]}}).encode()
        self.assertEqual(self.ask(body), {"shop.test": sender("shop.test", True, False)})

    def test_errors(self):
        for body, status, why in (
            (b'{"data": {"error": "ENDPOINT_PERMISSION_DENIED"}}', 200, "ENDPOINT_PERMISSION_DENIED"),
            (b'{"error": "bad key"}', 401, r"bad key \(HTTP 401\)"),
            (b"<html>", 502, "HTTP 502"),
            (b"[]", 200, "unexpected answer"),
            (b'{"data": {"domains": [1]}}', 200, "unexpected answer"),
        ):
            with self.subTest(body=body), self.assertRaisesRegex(mail_relay.RelayError, why):
                self.ask(body, status)

    def test_changes(self):
        sent = []

        def answer(request, timeout):
            sent.append((request.full_url.rpartition("/v3")[2], json.loads(request.data)))
            return io.BytesIO(b'{"data": {"domains": []}}')

        with patch.object(mail_relay.urllib.request, "urlopen", answer):
            client = mail_relay.Smtp2go("secret-key")
            client.domains()
            client.add("new.test")
            client.verify("new.test")
        wanted = [("/domain/view", {}), ("/domain/add", {"domain": "new.test", "auto_verify": False})]
        self.assertEqual(sent, [*wanted, ("/domain/verify", {"domain": "new.test"})])


class FakeRelay:
    """Keeps sender domains as the relay does. verifies: what a verification finds."""

    def __init__(self, *names, verifies=(True, True), lists=True):
        self.has = {name: sender(name) for name in names}
        self.verifies, self.lists, self.changes = verifies, lists, []

    def domains(self):
        return dict(self.has)

    def add(self, name):
        self.changes.append(("add", name))
        if self.lists:
            self.has[name] = sender(name, False, False)

    def verify(self, name):
        self.changes.append(("verify", name))
        self.has[name] = sender(name, *self.verifies)


class SenderDomain(unittest.TestCase):
    def test_from_nothing_to_verified(self):
        relay = FakeRelay("old.test")
        self.assertFalse(mail_sender.run(relay, "show", "new.test", 2)["added"])
        for _ in range(2):  # a second run changes nothing
            report = mail_sender.run(relay, "add", "new.test", 2)
        self.assertEqual(relay.changes, [("add", "new.test")])
        self.assertEqual(report["verified"], {"dkim": False, "return_path": False})
        self.assertEqual(report["sender_domains"], {"used": 2, "limit": 2})
        self.assertEqual(
            report["records"],
            [
                {"name": "s1._domainkey.new.test", "type": "CNAME", "value": "dkim.out.test"},
                {"name": "em1.new.test", "type": "CNAME", "value": "return.out.test"},
            ],
        )
        for _ in range(2):
            report = mail_sender.run(relay, "verify", "new.test", 2)
        self.assertEqual(relay.changes, [("add", "new.test"), ("verify", "new.test")])
        self.assertEqual(report["verified"], {"dkim": True, "return_path": True})

    def test_refused(self):
        full = FakeRelay("old.test")
        with self.assertRaisesRegex(ValueError, "all 1 sender domains are in use: old.test"):
            mail_sender.run(full, "add", "new.test", 1)
        with self.assertRaisesRegex(ValueError, "run sender add first"):
            mail_sender.run(full, "verify", "new.test", 1)
        self.assertEqual(full.changes, [])
        self.assertTrue(mail_sender.run(FakeRelay("new.test"), "add", "new.test", 1)["added"])
        self.assertTrue(mail_sender.run(FakeRelay("old.test"), "add", "new.test", None)["added"])
        with self.assertRaisesRegex(ValueError, "doesn't list it yet"):
            mail_sender.run(FakeRelay(lists=False), "add", "new.test", None)

    def command(self, *args, relay):
        with tempfile.TemporaryDirectory() as folder:
            config, secrets = Path(folder, "sites.yaml"), Path(folder, "secrets.yaml")
            config.write_text(INVENTORY, "utf-8")
            secrets.write_text("out-api: key\n", "utf-8")
            secrets.chmod(0o600)
            out = io.StringIO()
            with (
                patch.dict(mail_relay.CLIENTS, smtp2go=lambda key: relay),
                patch(
                    "sys.argv", ["x", "mail", "sender", *args, "--config", str(config), "--secrets", str(secrets)]
                ),
                contextlib.redirect_stdout(out),
            ):
                code = cli.run()
            return code, out.getvalue()

    def test_command(self):
        code, out = self.command("show", "Shop.test", relay=FakeRelay("shop.test"))
        self.assertEqual((code, json.loads(out)["relay"]), (0, "out"))
        relay = FakeRelay(verifies=(True, False))
        self.assertEqual(self.command("add", "shop.test", relay=relay)[0], 1)
        code, out = self.command("verify", "shop.test", relay=relay)
        self.assertEqual((code, json.loads(out)["verified"]["return_path"]), (1, False))
        for name, why in (("nowhere.test", "unknown domain"), ("shop.example", "sends no mail")):
            with self.assertRaisesRegex(ValueError, why):
                self.command("add", name, relay=relay)
        with patch.object(relay, "domains", side_effect=mail_relay.RelayError("no permission")):
            with self.assertRaisesRegex(ValueError, "out: no permission"):
                self.command("show", "shop.test", relay=relay)


class Warning(unittest.TestCase):
    def test_sender_uses_a_relay_that_works(self):
        routes = {"alerts@a.test": "one", "second@a.test": "one", "@a.test": "two", "@b.test": "three"}
        record = mail_hub.Record("/x", "ops@elsewhere.test", routes)

        def warning(*senders, age=7200):
            rows = [dict(sender=s, queue_id=str(i), arrival_time=0, recipients=[]) for i, s in enumerate(senders)]
            return mail_hub.stuck_mail(record, "\n".join(map(json.dumps, rows)), age)

        self.assertEqual(warning(), ("", ""))
        self.assertEqual(warning("alerts@a.test", age=3000), ("", ""))
        self.assertEqual(warning("user@a.test")[0], "alerts@a.test")
        self.assertEqual(warning("second@a.test")[0], "mail@a.test")
        self.assertEqual(warning("Alerts@a.test", "user@a.test")[0], "mail@b.test")
        self.assertEqual(warning("alerts@a.test", "user@a.test", "user@b.test")[0], "alerts@a.test")
        routes["mail@a.test"] = "one"  # an account with this very address goes through its own relay
        self.assertEqual(warning("alerts@a.test")[0], "mail@b.test")

    def test_text(self):
        record = mail_hub.Record("/x", "ops@elsewhere.test", {"@a.test": "one"})
        row = dict(sender="x\n@a.test", queue_id="Q1", arrival_time=0)
        row["recipients"] = [{"address": "y@b.test", "delay_reason": "refused\r\nBcc: z"}]
        text = mail_hub.stuck_mail(record, json.dumps(row), 7300)[1]
        self.assertIn("To: ops@elsewhere.test\n", text)
        self.assertIn("Q1, 2 h, from x?@a.test\n  to y@b.test: refused??Bcc: z\n", text)
