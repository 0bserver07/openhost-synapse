#!/usr/bin/env python3
"""
Seed the OpenHost zone owner as the Synapse admin on first boot (issue #1).

Registration is closed by default, so without this step a fresh server would
have NO way to create the first account. We register exactly one admin -- the
OpenHost owner -- using Synapse's registration shared secret, then hand the
generated credentials to the owner via the admin UI.

Flow (invoked from start.sh once Synapse is listening):

  1. Resolve the admin localpart from OPENHOST_OWNER_USERNAME (router-injected,
     default "owner"), or an explicit `synapse_admin_username` override.
  2. If `<admin>` already exists, do nothing (idempotent across restarts).
  3. Otherwise generate a random password, run `register_new_matrix_user`
     against the shared secret, and write the credentials to admin_account.json
     in the data dir so the owner can retrieve them from the admin UI.

We FAIL LOUD: any unexpected error (missing shared secret, registration
failure) exits non-zero so the deploy surfaces it, rather than leaving a server
that silently has no admin.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from synapse_config import ConfigError
from synapse_config import generate_password
from synapse_config import normalize_admin_localpart

# Where Synapse listens for the client API inside the container (Caddy proxies
# 3000 -> 8008; registration talks to Synapse directly).
SYNAPSE_CLIENT_URL = "http://localhost:8008"


def read_shared_secret(homeserver_yaml: Path) -> str:
    """Return registration_shared_secret from homeserver.yaml, or raise."""
    try:
        config = yaml.safe_load(homeserver_yaml.read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"could not read {homeserver_yaml}: {exc}") from exc
    if not isinstance(config, dict):
        raise ConfigError(f"{homeserver_yaml} did not parse to a mapping")
    secret = config.get("registration_shared_secret")
    if not secret or not isinstance(secret, str):
        raise ConfigError(
            f"{homeserver_yaml} has no registration_shared_secret; "
            "cannot seed the admin account"
        )
    return secret


def admin_user_exists(localpart: str, server_name: str) -> bool:
    """True if @localpart:server_name already has an account.

    Re-running register for an existing user returns a non-zero exit; we detect
    existence up front so a normal restart is a clean no-op. We query Synapse's
    own client API (the account either resolves or 404s) without DB coupling.
    """
    user_id = f"@{localpart}:{server_name}"
    try:
        result = subprocess.run(
            [
                "curl",
                "-s",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                f"{SYNAPSE_CLIENT_URL}/_matrix/client/v3/profile/{user_id}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError(f"could not query Synapse for existing admin: {exc}") from exc
    code = result.stdout.strip()
    # 200 -> exists; 404 -> does not exist. Anything else is unexpected and we
    # refuse to guess (the caller will retry once Synapse is fully up).
    if code == "200":
        return True
    if code == "404":
        return False
    raise ConfigError(
        f"unexpected status {code!r} probing {user_id}; "
        "Synapse may not be ready yet"
    )


def register_admin(localpart: str, password: str, shared_secret: str) -> None:
    """Register `localpart` as a server admin via register_new_matrix_user."""
    cmd = [
        "register_new_matrix_user",
        "-u",
        localpart,
        "-p",
        password,
        "-a",  # make this user a server admin
        "-k",
        shared_secret,
        SYNAPSE_CLIENT_URL,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError(f"register_new_matrix_user failed to run: {exc}") from exc
    if result.returncode != 0:
        raise ConfigError(
            "register_new_matrix_user exited "
            f"{result.returncode}: {result.stderr.strip() or result.stdout.strip()}"
        )


def write_credentials(creds_path: Path, localpart: str, password: str, server_name: str) -> None:
    """Persist the seeded admin's credentials for the owner to retrieve."""
    payload = {
        "user_id": f"@{localpart}:{server_name}",
        "username": localpart,
        "password": password,
        "note": (
            "Auto-generated Synapse admin for the OpenHost owner. "
            "Sign in with a Matrix client, then change this password. "
            "Registration is invite-only: issue tokens from the admin UI."
        ),
    }
    creds_path.write_text(json.dumps(payload, indent=2) + "\n")
    try:
        creds_path.chmod(0o600)
    except OSError:
        # Best-effort hardening; ownership is already constrained to the app uid.
        pass


def main() -> int:
    data_dir = Path(os.environ.get("OPENHOST_APP_DATA_DIR", "/data"))
    homeserver_yaml = data_dir / "homeserver.yaml"
    creds_path = data_dir / "admin_account.json"

    server_name = os.environ.get("SYNAPSE_SERVER_NAME")
    if not server_name:
        raise ConfigError("SYNAPSE_SERVER_NAME is not set; cannot seed admin")

    # Explicit override wins; otherwise use the router-injected owner handle.
    raw_admin = os.environ.get("SYNAPSE_ADMIN_USERNAME") or os.environ.get("OPENHOST_OWNER_USERNAME")
    localpart = normalize_admin_localpart(raw_admin)

    if admin_user_exists(localpart, server_name):
        print(f"seed_admin: @{localpart}:{server_name} already exists, nothing to do")
        return 0

    shared_secret = read_shared_secret(homeserver_yaml)
    password = generate_password()
    register_admin(localpart, password, shared_secret)
    write_credentials(creds_path, localpart, password, server_name)
    print(
        f"seed_admin: created admin @{localpart}:{server_name}; "
        f"credentials written to {creds_path}"
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ConfigError as exc:
        sys.stderr.write(f"seed_admin: FATAL: {exc}\n")
        sys.exit(1)
