#!/bin/sh
set -e

# OpenHost mounts persistent storage at OPENHOST_APP_DATA_DIR.
# Inside the container this is /data/app_data/<app_name>, NOT /data itself.
# Synapse's start.py defaults to /data for config, keys, and the SQLite DB.
# We tell Synapse to use the persistent directory via SYNAPSE_CONFIG_DIR and
# SYNAPSE_CONFIG_PATH, and redirect any hardcoded /data references via symlinks.
DATA_DIR="${OPENHOST_APP_DATA_DIR:-/data}"

# Point Synapse's config/data dirs at persistent storage so homeserver.yaml,
# signing keys, media_store, and the SQLite DB all land on the volume.
export SYNAPSE_CONFIG_DIR="$DATA_DIR"
export SYNAPSE_CONFIG_PATH="$DATA_DIR/homeserver.yaml"
export SYNAPSE_DATA_DIR="$DATA_DIR"

SETTINGS_FILE="$DATA_DIR/openhost_settings.json"

mkdir -p "$DATA_DIR"

# ---------------------------------------------------------------------------
# openhost_settings.json — source of truth for admin-controlled toggles.
# Written once on first boot; thereafter managed by the admin UI.
# ---------------------------------------------------------------------------
if [ ! -f "$SETTINGS_FILE" ]; then
    # Security default (issue #1): registration is CLOSED. The OpenHost owner is
    # seeded as the sole admin below; everyone else joins by invitation token.
    cat > "$SETTINGS_FILE" <<'EOF'
{
  "federation_enabled": false,
  "open_registration": false
}
EOF
    echo "Created default settings: $SETTINGS_FILE"
fi

# Make our config module importable (it lives next to this script in /app).
export PYTHONPATH="/app:${PYTHONPATH:-}"

# Echo the effective settings. synapse_config.load_settings is the single source
# of truth and fails loud on a malformed settings file rather than guessing.
python3 -c "
import sys
from pathlib import Path
from synapse_config import load_settings, ConfigError
try:
    s = load_settings(Path('$SETTINGS_FILE'))
except ConfigError as e:
    sys.stderr.write('FATAL: ' + str(e) + '\n')
    sys.exit(1)
print('Settings: federation_enabled=%s open_registration=%s'
      % (str(s['federation_enabled']).lower(), str(s['open_registration']).lower()))
"

# Synapse's start.py hardcodes a few paths under /data (secret key files,
# appservices glob).  If persistent storage is elsewhere, symlink individual
# items so those hardcoded reads/writes hit the persistent directory.
if [ "$DATA_DIR" != "/data" ]; then
    # Migrate any existing data that landed on the ephemeral /data to
    # persistent storage (one-time fix for prior broken deployments).
    for f in /data/homeserver.yaml /data/*.signing.key /data/*.key /data/*.log.config; do
        [ -e "$f" ] || continue
        base="$(basename "$f")"
        if [ ! -e "$DATA_DIR/$base" ]; then
            echo "Migrating $f -> $DATA_DIR/$base"
            cp -a "$f" "$DATA_DIR/$base"
        fi
    done
    for d in /data/media_store /data/uploads; do
        [ -d "$d" ] || continue
        base="$(basename "$d")"
        if [ ! -e "$DATA_DIR/$base" ]; then
            echo "Migrating $d -> $DATA_DIR/$base"
            cp -a "$d" "$DATA_DIR/$base"
        fi
    done

    # Symlink /data items -> persistent dir so hardcoded /data/<file> paths
    # resolve correctly.  We can't replace /data itself (it contains the
    # bind-mount at /data/app_data), so we link individual entries.
    for f in "$DATA_DIR"/*; do
        [ -e "$f" ] || continue
        base="$(basename "$f")"
        target="/data/$base"
        # Don't clobber the app_data mount point
        [ "$base" = "app_data" ] && continue
        if [ ! -L "$target" ]; then
            rm -rf "$target" 2>/dev/null || true
            ln -sfn "$f" "$target"
        fi
    done
fi

# Derive server name and public URL from OpenHost environment variables
if [ -n "$OPENHOST_ZONE_DOMAIN" ]; then
    APP_SUBDOMAIN="${OPENHOST_APP_NAME:-synapse}"
    SERVER_NAME="${APP_SUBDOMAIN}.${OPENHOST_ZONE_DOMAIN}"

    case "$OPENHOST_ZONE_DOMAIN" in
        lvh.me|*.lvh.me|localhost|*.localhost)
            # Dev environment — use http with the router's external port
            ROUTER_PORT=""
            if [ -n "$OPENHOST_ROUTER_URL" ]; then
                ROUTER_PORT=$(echo "$OPENHOST_ROUTER_URL" | sed -n 's/.*:\([0-9]*\)$/\1/p')
            fi
            PUBLIC_BASEURL="http://${SERVER_NAME}${ROUTER_PORT:+:$ROUTER_PORT}/"
            ;;
        *)
            # Production — HTTPS on standard port
            PUBLIC_BASEURL="https://${SERVER_NAME}/"
            ;;
    esac
else
    SERVER_NAME="${SYNAPSE_SERVER_NAME:-localhost}"
    PUBLIC_BASEURL="http://localhost:3000/"
fi

export SYNAPSE_SERVER_NAME="$SERVER_NAME"
export SYNAPSE_REPORT_STATS="no"

# Tell upstream start.py to run Synapse as UID/GID 1000 (host user) instead
# of the default 991, so persistent data ownership stays consistent.
export UID=1000
export GID=1000

echo "Synapse starting: server_name=$SERVER_NAME public_baseurl=$PUBLIC_BASEURL data_dir=$DATA_DIR"

# Generate config on first boot if homeserver.yaml doesn't exist
if [ ! -f "$DATA_DIR/homeserver.yaml" ]; then
    echo "First boot: generating Synapse config for server name: $SERVER_NAME"

    # Ensure ownership before generate (it runs as uid 1000 via gosu)
    chown -R 1000:1000 "$DATA_DIR" 2>/dev/null || true

    /start.py generate

    # The generate command may write keys to /data/ (hardcoded).
    # Move them to the persistent dir if they landed there.
    if [ "$DATA_DIR" != "/data" ]; then
        for f in /data/*.key /data/*.log.config /data/homeserver.yaml; do
            [ -e "$f" ] || continue
            base="$(basename "$f")"
            if [ ! -e "$DATA_DIR/$base" ]; then
                mv "$f" "$DATA_DIR/$base"
            fi
            # Symlink so /data/<file> still resolves
            [ -L "/data/$base" ] || ln -sfn "$DATA_DIR/$base" "/data/$base"
        done
    fi

    # Patch the generated config with OpenHost-friendly defaults.
    # Also override paths so Synapse reads/writes the persistent dir.
    cat >> "$DATA_DIR/homeserver.yaml" <<EOF

# OpenHost overrides
public_baseurl: "$PUBLIC_BASEURL"
suppress_key_server_warning: true
media_store_path: "$DATA_DIR/media_store"
EOF

    # Guarantee a registration_shared_secret so we can seed the owner admin on
    # first boot even though open registration is off. `/start.py generate`
    # normally writes one; if it didn't, add a strong random secret ourselves.
    if ! grep -q "^registration_shared_secret:" "$DATA_DIR/homeserver.yaml"; then
        SHARED_SECRET=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
        printf 'registration_shared_secret: "%s"\n' "$SHARED_SECRET" >> "$DATA_DIR/homeserver.yaml"
        echo "Added registration_shared_secret for owner-admin seeding"
    fi

    echo "Config generated successfully"
else
    echo "Existing config found, updating public_baseurl and media_store_path"
    # Update public_baseurl on restart (domain may change between dev/prod)
    if grep -q "^public_baseurl:" "$DATA_DIR/homeserver.yaml"; then
        sed -i "s|^public_baseurl:.*|public_baseurl: \"$PUBLIC_BASEURL\"|" "$DATA_DIR/homeserver.yaml"
    fi
    # Ensure media_store_path points to persistent storage
    if grep -q "^media_store_path:" "$DATA_DIR/homeserver.yaml"; then
        sed -i "s|^media_store_path:.*|media_store_path: \"$DATA_DIR/media_store\"|" "$DATA_DIR/homeserver.yaml"
    elif ! grep -q "media_store_path:" "$DATA_DIR/homeserver.yaml"; then
        echo "media_store_path: \"$DATA_DIR/media_store\"" >> "$DATA_DIR/homeserver.yaml"
    fi
fi

# ---------------------------------------------------------------------------
# Apply federation + registration settings from openhost_settings.json.
# synapse_config.apply_settings is the single source of truth (shared with the
# admin UI) and is unit-tested. It patches the federation listener + domain
# whitelist and the registration keys: closed by default, and invite-token
# gated (registration_requires_token) when the owner opts others in.
# ---------------------------------------------------------------------------
python3 -c "
import sys
from pathlib import Path
from synapse_config import load_settings, apply_settings, ConfigError

path = Path('$DATA_DIR/homeserver.yaml')
try:
    settings = load_settings(Path('$SETTINGS_FILE'))
    content = path.read_text()
except (ConfigError, OSError) as e:
    sys.stderr.write('FATAL: could not apply settings: ' + str(e) + '\n')
    sys.exit(1)

path.write_text(apply_settings(content, settings))
print('Applied settings: federation_enabled=%s open_registration=%s (invite-only when on)'
      % (str(settings['federation_enabled']).lower(), str(settings['open_registration']).lower()))
"

# Always ensure relaxed rate limits (small personal server)
if ! grep -q "^rc_login:" "$DATA_DIR/homeserver.yaml"; then
    cat >> "$DATA_DIR/homeserver.yaml" <<EOF

# Relaxed rate limits for personal server
rc_login:
  address:
    per_second: 10
    burst_count: 50
  account:
    per_second: 10
    burst_count: 50
  failed_attempts:
    per_second: 10
    burst_count: 50
EOF
fi

# Ensure the SQLite database path points to persistent storage.
# Synapse defaults to /data/homeserver.db — redirect it.
if grep -q "^database:" "$DATA_DIR/homeserver.yaml"; then
    if grep -q "/data/homeserver.db" "$DATA_DIR/homeserver.yaml"; then
        sed -i "s|/data/homeserver.db|$DATA_DIR/homeserver.db|g" "$DATA_DIR/homeserver.yaml"
    fi
fi

# Generate Caddyfile from template with .well-known client discovery.
sed -e "s|SERVER_NAME_PLACEHOLDER|${SERVER_NAME}|g" \
    -e "s|PUBLIC_BASEURL_PLACEHOLDER|${PUBLIC_BASEURL}|g" \
    /app/Caddyfile.template > /app/Caddyfile
echo "well-known: client_base=${PUBLIC_BASEURL}"

# Fix ownership for the host user (UID 1000)
chown -R 1000:1000 "$DATA_DIR" 2>/dev/null || true

# Start Caddy in background — it serves .well-known, rewrites Host from
# X-Forwarded-Host, and proxies to Synapse on port 8008.
caddy run --config /app/Caddyfile &
CADDY_PID=$!
echo "Caddy started (PID $CADDY_PID)"

# Start the admin UI in background
OPENHOST_APP_DATA_DIR="$DATA_DIR" python3 /app/admin.py &
ADMIN_PID=$!
echo "Admin UI started (PID $ADMIN_PID)"

# ---------------------------------------------------------------------------
# Seed the OpenHost owner as the Synapse admin (issue #1).
# Registration is closed, so without this a fresh server has no first account.
# Synapse must be listening first, so wait for its client API, then seed once.
# seed_admin.py is idempotent (no-op if the admin already exists) and fails
# loud; we surface a non-fatal warning here so a seeding hiccup doesn't crash
# the whole container, but the failure is still logged for the deploy to see.
# ---------------------------------------------------------------------------
(
    # Wait up to ~60s for Synapse to answer the client API on port 8008.
    i=0
    while [ "$i" -lt 60 ]; do
        if curl -sf -o /dev/null "http://localhost:8008/_matrix/client/versions"; then
            break
        fi
        i=$((i + 1))
        sleep 1
    done
    if [ "$i" -ge 60 ]; then
        echo "seed_admin: Synapse did not become ready within 60s; skipping seed this boot" >&2
    else
        OPENHOST_APP_DATA_DIR="$DATA_DIR" \
        SYNAPSE_SERVER_NAME="$SERVER_NAME" \
        python3 /app/seed_admin.py \
            || echo "seed_admin: WARNING: admin seeding failed (see error above)" >&2
    fi
) &

# Hand off to the official Synapse entrypoint
echo "Starting Synapse..."
exec /start.py
