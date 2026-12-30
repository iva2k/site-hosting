"""SMTP2GO client: the only file that talks to a relay's API (v3, https://developers.smtp2go.com).

It reads, and adds and verifies a sender domain. The key goes in a header, never in a URL or a message. SMTP2GO shows
errors both at the top of the answer and under "data", so both are read.
"""

import json
import urllib.error
import urllib.request
from dataclasses import dataclass

API = "https://api.smtp2go.com/v3"


class RelayError(Exception):
    pass


@dataclass
class Sender:
    """A domain that the relay sends for, and the two CNAME records that it asks for."""

    dkim: bool  # the relay found the record
    return_path: bool
    dkim_record: tuple[str, str]  # name, target
    return_path_record: tuple[str, str]


@dataclass
class Usage:
    used: int
    limit: int
    end: str  # the day the month's allowance starts again, YYYY-MM-DD


class Smtp2go:
    def __init__(self, key: str, timeout: int = 30):
        self._key, self._timeout = key, timeout

    def _call(self, path: str, **values: str | bool) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "site-hosting",
            "X-Smtp2go-Api-Key": self._key,
        }
        request = urllib.request.Request(
            API + path, data=json.dumps(values).encode(), method="POST", headers=headers
        )
        status = None
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as answer:
                body = answer.read()
        except urllib.error.HTTPError as error:
            status, body = error.code, error.read()
        except OSError as error:
            raise RelayError(f"{path}: {error}") from None
        except ValueError:  # a key that can't be a header: the error's text would hold it
            raise RelayError(f"{path}: the API key has characters that a key can't have") from None
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        data = parsed.get("data") if isinstance(parsed, dict) else None
        for part in (parsed, data):
            if isinstance(part, dict) and part.get("error"):
                raise RelayError(f"{path}: {part['error']}" + (f" (HTTP {status})" if status else ""))
        if status or not isinstance(data, dict):
            raise RelayError(f"{path}: " + (f"HTTP {status}" if status else "unexpected answer"))
        return data

    def domains(self) -> dict[str, Sender]:
        """Every sender domain of the account."""
        found = {}
        try:
            for entry in self._call("/domain/view")["domains"]:
                row = entry["domain"]
                name = row["fulldomain"].lower()
                found[name] = Sender(
                    row["dkim_verified"] is True,
                    row["rpath_verified"] is True,
                    (f"{row.get('dkim_selector')}._domainkey.{name}", str(row.get("dkim_value"))),
                    (f"{row.get('rpath_selector')}.{name}", str(row.get("rpath_value"))),
                )
        except (KeyError, TypeError, AttributeError):
            raise RelayError("/domain/view: unexpected answer") from None
        return found

    def add(self, name: str) -> None:
        """Take a sender slot. Its records can't be in DNS yet, so there is nothing to verify."""
        self._call("/domain/add", domain=name, auto_verify=False)

    def verify(self, name: str) -> None:
        """Look for the records now, instead of at the relay's next round."""
        self._call("/domain/verify", domain=name)

    def usage(self) -> Usage:
        """The messages sent in this month's cycle, and the plan's limit."""
        data = self._call("/stats/email_cycle")
        try:
            return Usage(int(data["cycle_used"]), int(data["cycle_max"]), str(data["cycle_end"])[:10])
        except (KeyError, TypeError, ValueError):
            raise RelayError("/stats/email_cycle: unexpected answer") from None


CLIENTS = {"smtp2go": Smtp2go}
