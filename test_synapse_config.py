#!/usr/bin/env python3
"""
Unit tests for synapse_config (issue #1: default-secure registration).

Runs on a plain `python3` (stdlib unittest + PyYAML, both present in the Synapse
image), so it needs no pixi/extra deps for this satellite app:

    python3 -m unittest test_synapse_config -v

These cover the config-generation logic we CAN verify without a container:
defaults are closed, settings parsing fails loud, the admin localpart is derived
from the OpenHost owner, and the rendered homeserver.yaml stays well-formed YAML
with registration closed (and invite-only, never anonymous, when enabled).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import yaml

import synapse_config as sc

# A homeserver.yaml shaped like `/start.py generate` output, plus the OpenHost
# overrides start.sh appends on first boot.
GENERATED_YAML = """\
server_name: "synapse.test.imbue.com"
pid_file: /data/homeserver.pid
listeners:
  - port: 8008
    tls: false
    type: http
    x_forwarded: true
    resources:
      - names: [client]
        compress: false
database:
  name: sqlite3
  args:
    database: /data/homeserver.db
registration_shared_secret: "ZZZZsharedsecretZZZZ"
report_stats: false

# OpenHost overrides
public_baseurl: "https://synapse.test.imbue.com/"
suppress_key_server_warning: true
media_store_path: "/data/media_store"
"""


class DefaultsTest(unittest.TestCase):
    def test_registration_closed_by_default(self):
        self.assertFalse(sc.DEFAULT_SETTINGS["open_registration"])
        self.assertFalse(sc.default_settings()["open_registration"])

    def test_federation_disabled_by_default(self):
        self.assertFalse(sc.default_settings()["federation_enabled"])

    def test_default_settings_returns_fresh_copy(self):
        a = sc.default_settings()
        a["open_registration"] = True
        self.assertFalse(sc.default_settings()["open_registration"])


class LoadSettingsTest(unittest.TestCase):
    def _write(self, text: str) -> Path:
        d = Path(tempfile.mkdtemp())
        p = d / "openhost_settings.json"
        p.write_text(text)
        return p

    def test_missing_file_yields_secure_defaults(self):
        p = Path(tempfile.mkdtemp()) / "nope.json"
        self.assertEqual(sc.load_settings(p), {"federation_enabled": False, "open_registration": False})

    def test_partial_file_merges_defaults(self):
        p = self._write(json.dumps({"federation_enabled": True}))
        s = sc.load_settings(p)
        self.assertTrue(s["federation_enabled"])
        self.assertFalse(s["open_registration"])  # default fills in, still closed

    def test_malformed_json_raises(self):
        p = self._write("{not json")
        with self.assertRaises(sc.ConfigError):
            sc.load_settings(p)

    def test_non_object_json_raises(self):
        p = self._write("[1, 2, 3]")
        with self.assertRaises(sc.ConfigError):
            sc.load_settings(p)

    def test_non_boolean_toggle_raises(self):
        # We refuse to silently coerce "true"/1 into a real bool.
        p = self._write(json.dumps({"open_registration": "true"}))
        with self.assertRaises(sc.ConfigError):
            sc.load_settings(p)


class AdminLocalpartTest(unittest.TestCase):
    def test_owner_username_used(self):
        self.assertEqual(sc.normalize_admin_localpart("alice"), "alice")

    def test_empty_falls_back_to_owner(self):
        self.assertEqual(sc.normalize_admin_localpart(""), sc.DEFAULT_OWNER_USERNAME)
        self.assertEqual(sc.normalize_admin_localpart(None), sc.DEFAULT_OWNER_USERNAME)

    def test_lowercased(self):
        self.assertEqual(sc.normalize_admin_localpart("Alice"), "alice")

    def test_whitespace_trimmed(self):
        self.assertEqual(sc.normalize_admin_localpart("  bob "), "bob")

    def test_invalid_localpart_raises(self):
        for bad in ["-leading", "has space", "weird!char", "@notlocal"]:
            with self.subTest(bad=bad):
                with self.assertRaises(sc.ConfigError):
                    sc.normalize_admin_localpart(bad)

    def test_password_is_random_and_long(self):
        a, b = sc.generate_password(), sc.generate_password()
        self.assertNotEqual(a, b)
        self.assertGreaterEqual(len(a), 24)

    def test_password_rejects_weak_entropy(self):
        with self.assertRaises(sc.ConfigError):
            sc.generate_password(num_bytes=8)


class RegistrationPatchTest(unittest.TestCase):
    def _reg_keys(self, content: str) -> dict:
        return yaml.safe_load(content)

    def test_closed_default(self):
        out = sc.apply_registration(GENERATED_YAML, open_registration=False)
        parsed = self._reg_keys(out)
        self.assertFalse(parsed["enable_registration"])
        self.assertFalse(parsed["enable_registration_without_verification"])
        # Token requirement is set even while closed, so flipping it on stays safe.
        self.assertTrue(parsed["registration_requires_token"])

    def test_open_is_invite_only_not_anonymous(self):
        out = sc.apply_registration(GENERATED_YAML, open_registration=True)
        parsed = self._reg_keys(out)
        self.assertTrue(parsed["enable_registration"])
        # The key security property of issue #1: enabling registration must NOT
        # mean anonymous open signup. Verification-less signup stays OFF and a
        # token is required.
        self.assertFalse(parsed["enable_registration_without_verification"])
        self.assertTrue(parsed["registration_requires_token"])

    def test_idempotent(self):
        once = sc.apply_registration(GENERATED_YAML, open_registration=False)
        twice = sc.apply_registration(once, open_registration=False)
        self.assertEqual(
            {k: yaml.safe_load(twice)[k] for k in (
                "enable_registration",
                "enable_registration_without_verification",
                "registration_requires_token",
            )},
            {"enable_registration": False,
             "enable_registration_without_verification": False,
             "registration_requires_token": True},
        )

    def test_toggle_open_then_closed(self):
        opened = sc.apply_registration(GENERATED_YAML, open_registration=True)
        self.assertTrue(yaml.safe_load(opened)["enable_registration"])
        closed = sc.apply_registration(opened, open_registration=False)
        self.assertFalse(yaml.safe_load(closed)["enable_registration"])


class FederationPatchTest(unittest.TestCase):
    def test_disabled_blocks_all(self):
        out = sc.apply_federation(GENERATED_YAML, enabled=False)
        parsed = yaml.safe_load(out)
        self.assertEqual(parsed["federation_domain_whitelist"], [])
        # listener stays client-only
        names = parsed["listeners"][0]["resources"][0]["names"]
        self.assertEqual(names, ["client"])

    def test_enabled_adds_listener_and_drops_whitelist(self):
        out = sc.apply_federation(GENERATED_YAML, enabled=True)
        parsed = yaml.safe_load(out)
        self.assertNotIn("federation_domain_whitelist", parsed)
        names = parsed["listeners"][0]["resources"][0]["names"]
        self.assertEqual(names, ["client", "federation"])


class ApplySettingsRoundTripTest(unittest.TestCase):
    """The whole pipeline must yield well-formed YAML (the thing we can verify
    locally without running Synapse)."""

    def test_default_render_is_valid_yaml_and_secure(self):
        out = sc.apply_settings(GENERATED_YAML, sc.default_settings())
        parsed = yaml.safe_load(out)  # raises if not well-formed
        self.assertIsInstance(parsed, dict)
        self.assertFalse(parsed["enable_registration"])
        self.assertTrue(parsed["registration_requires_token"])
        self.assertEqual(parsed["federation_domain_whitelist"], [])
        # Seeding precondition: the shared secret survived patching.
        self.assertTrue(parsed["registration_shared_secret"])

    def test_all_on_render_is_valid_yaml(self):
        out = sc.apply_settings(
            GENERATED_YAML,
            {"federation_enabled": True, "open_registration": True},
        )
        parsed = yaml.safe_load(out)
        self.assertTrue(parsed["enable_registration"])
        self.assertFalse(parsed["enable_registration_without_verification"])
        self.assertNotIn("federation_domain_whitelist", parsed)


if __name__ == "__main__":
    unittest.main()
