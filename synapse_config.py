#!/usr/bin/env python3
"""
Config logic for the OpenHost Synapse app.

This module holds the pure, testable pieces of the startup flow that used to
live inline in start.sh and admin.py:

  - default admin-controlled settings (federation / registration)
  - patching homeserver.yaml for registration (closed + invite-token gated)
  - patching homeserver.yaml for federation (listener + domain whitelist)
  - deriving the admin account to seed on first boot

Design notes
------------
Security default (issue #1): registration is CLOSED by default. A single admin
account -- the OpenHost zone owner -- is seeded on first boot. When the owner
later opts in to letting other people join (via the admin UI), registration is
INVITE-ONLY: Synapse's `registration_requires_token` is set, so new accounts
need a registration token the owner hands out, never anonymous open signup.

We never silently fall back: callers that read settings or seed the admin raise
on malformed input rather than guessing. The shell entrypoint mirrors Synapse's
own keys so `homeserver.yaml` stays the single source of truth Synapse reads.

This module only depends on the stdlib plus PyYAML, both of which ship in the
matrixdotorg/synapse image, so it runs in-container with no extra deps and is
unit-testable on a plain `python3` (no pixi required for this satellite app).
"""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path
from typing import Any

# Mirrors compute_space DEFAULT_OWNER_USERNAME: when the router can't tell us
# who the owner is, it injects "owner" as OPENHOST_OWNER_USERNAME. We use the
# same fallback so the seeded Matrix admin matches the zone owner's handle.
DEFAULT_OWNER_USERNAME = "owner"

# Matrix localparts are a restricted grammar. We additionally lowercase and
# forbid a leading non-alphanumeric so the resulting @user:server is well-formed
# and matches the handle OpenHost itself enforces for owner usernames.
_LOCALPART_RE = re.compile(r"^[a-z0-9][a-z0-9._=\-/]*$")

# Admin-controlled toggles, persisted to openhost_settings.json. These are the
# source of truth the admin UI edits; start.sh reads them on every boot and
# patches homeserver.yaml to match.
#
# NOTE the security-relevant default: open_registration defaults to FALSE.
DEFAULT_SETTINGS: dict[str, bool] = {
    "federation_enabled": False,
    "open_registration": False,
}


class ConfigError(Exception):
    """Raised on misconfiguration. We fail loud rather than guess a default."""


# ---------------------------------------------------------------------------
# Settings (openhost_settings.json)
# ---------------------------------------------------------------------------

def default_settings() -> dict[str, bool]:
    """A fresh copy of the default admin settings (registration CLOSED)."""
    return dict(DEFAULT_SETTINGS)


def load_settings(settings_path: Path) -> dict[str, bool]:
    """Load settings, filling missing keys from defaults.

    Raises ConfigError if the file exists but is not valid JSON, or if a known
    key holds a non-boolean -- we never silently coerce a bad toggle.
    """
    if not settings_path.exists():
        return default_settings()
    try:
        raw: Any = json.loads(settings_path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise ConfigError(f"could not read settings file {settings_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"settings file {settings_path} must contain a JSON object")
    merged = default_settings()
    for key, value in raw.items():
        if key in merged and not isinstance(value, bool):
            raise ConfigError(f"settings key {key!r} must be a boolean, got {type(value).__name__}")
        merged[key] = value
    return merged


def dump_settings(settings: dict[str, bool]) -> str:
    """Serialize settings to the on-disk JSON form (trailing newline)."""
    return json.dumps(settings, indent=2) + "\n"


# ---------------------------------------------------------------------------
# Admin account derivation
# ---------------------------------------------------------------------------

def normalize_admin_localpart(raw: str | None) -> str:
    """Derive and validate the admin's Matrix localpart from a raw value.

    `raw` is typically OPENHOST_OWNER_USERNAME (or an explicit override). An
    empty / unset value falls back to DEFAULT_OWNER_USERNAME. Returns a valid
    lowercase localpart or raises ConfigError -- we never seed an admin under a
    name Synapse would reject, because that would silently leave the server
    with NO admin and open the door to whoever registers first.
    """
    candidate = (raw or "").strip().lower()
    if not candidate:
        candidate = DEFAULT_OWNER_USERNAME
    if not _LOCALPART_RE.match(candidate):
        raise ConfigError(
            f"admin username {candidate!r} is not a valid Matrix localpart; "
            "set OPENHOST_OWNER_USERNAME / synapse_admin_username to a value matching "
            f"{_LOCALPART_RE.pattern}"
        )
    return candidate


def generate_password(num_bytes: int = 24) -> str:
    """Generate a URL-safe random password for the seeded admin account."""
    if num_bytes < 16:
        raise ConfigError("admin password must be derived from at least 16 random bytes")
    return secrets.token_urlsafe(num_bytes)


# ---------------------------------------------------------------------------
# homeserver.yaml patching -- registration
# ---------------------------------------------------------------------------

def _set_top_level_key(content: str, key: str, value: str) -> str:
    """Set a top-level scalar key, replacing an existing line or appending it.

    `value` is inserted verbatim (already-rendered YAML scalar, e.g. "true").
    """
    pattern = rf"^{re.escape(key)}:.*$"
    replacement = f"{key}: {value}"
    if re.search(pattern, content, flags=re.MULTILINE):
        return re.sub(pattern, replacement, content, flags=re.MULTILINE)
    return content.rstrip() + f"\n{replacement}\n"


def apply_registration(content: str, open_registration: bool) -> str:
    """Patch homeserver.yaml registration keys for the given policy.

    Closed (default): enable_registration=false and, defensively, registration
    without verification is also off.

    Open-by-owner-choice: enable_registration=true BUT
    enable_registration_without_verification=false and
    registration_requires_token=true -- i.e. invite-only via registration
    tokens, never anonymous open signup. This is the "subsequent users join by
    invitation" half of issue #1.
    """
    if open_registration:
        content = _set_top_level_key(content, "enable_registration", "true")
        content = _set_top_level_key(content, "enable_registration_without_verification", "false")
        content = _set_top_level_key(content, "registration_requires_token", "true")
    else:
        content = _set_top_level_key(content, "enable_registration", "false")
        content = _set_top_level_key(content, "enable_registration_without_verification", "false")
        content = _set_top_level_key(content, "registration_requires_token", "true")
    return content


# ---------------------------------------------------------------------------
# homeserver.yaml patching -- federation (kept behaviorally identical to the
# original start.sh / admin.py logic; centralized here so both share it)
# ---------------------------------------------------------------------------

def _patch_federation_listener(content: str, enabled: bool) -> str:
    """Add or remove 'federation' from the inline listener names list.

    Matches `names: [client]` / `names: [client, federation]` (optionally as a
    `- names: [...]` list item) and rewrites the bracketed list wholesale. The
    captured prefix stops *before* the `[` so we emit exactly one bracket.
    """
    def replace_names(_m: re.Match[str]) -> str:
        prefix = _m.group(1)  # up to and including "names: " (no bracket)
        return prefix + ("[client, federation]" if enabled else "[client]")

    pattern = r"((?:-\s+)?names:\s*)\[client(?:,\s*federation)?\]"
    return re.sub(pattern, replace_names, content)


def _set_federation_domain_whitelist(content: str, enabled: bool) -> str:
    """Block all federation when disabled (empty whitelist); lift it when on."""
    content = re.sub(r"\n# Federation disabled[^\n]*\n", "\n", content)
    content = re.sub(r"^federation_domain_whitelist:.*$", "", content, flags=re.MULTILINE)
    content = re.sub(r"\n{3,}", "\n\n", content)
    if not enabled:
        content = content.rstrip() + (
            "\n\n# Federation disabled -- personal server.\n"
            "federation_domain_whitelist: []\n"
        )
    return content


def apply_federation(content: str, enabled: bool) -> str:
    content = _patch_federation_listener(content, enabled)
    content = _set_federation_domain_whitelist(content, enabled)
    return content


# ---------------------------------------------------------------------------
# Combined apply -- single source of truth used by start.sh and admin.py
# ---------------------------------------------------------------------------

def apply_settings(content: str, settings: dict[str, bool]) -> str:
    """Apply all admin-controlled settings to homeserver.yaml content."""
    content = apply_registration(content, settings["open_registration"])
    content = apply_federation(content, settings["federation_enabled"])
    return content
