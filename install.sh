#!/bin/sh
# Installs or updates TracPilot for the current user. No sudo needed.
#   curl -LsSf https://raw.githubusercontent.com/saadshaikh3/tracpilot/main/install.sh | sh
# TRACPILOT_NO_SETUP=1 skips the setup wizard. TRACPILOT_SOURCE installs from another place.
set -eu

main() {
    repo="saadshaikh3/tracpilot"
    PATH="$HOME/.local/bin:$PATH"
    export PATH

    if ! command -v uv >/dev/null 2>&1; then
        echo "Installing uv, which TracPilot uses to run..."
        curl -LsSf https://astral.sh/uv/install.sh | sh
    fi

    source="${TRACPILOT_SOURCE:-}"
    if [ -z "$source" ]; then
        # The latest release's page address ends in its tag. Without a release it doesn't.
        latest=$(curl -LsSf -o /dev/null -w '%{url_effective}' "https://github.com/$repo/releases/latest")
        case "$latest" in
            */releases/tag/*) source="https://github.com/$repo/archive/refs/tags/${latest##*/}.zip" ;;
            *) source="https://github.com/$repo/archive/refs/heads/main.zip" ;;
        esac
    fi

    echo "Installing TracPilot..."
    uv tool install --force --reinstall-package tracpilot --refresh-package tracpilot \
        --python 3.13 "tracpilot @ $source"
    tracpilot="$(uv tool dir --bin)/tracpilot"

    echo "Downloading the browser TracPilot uses..."
    "$tracpilot" install-browser

    echo
    echo "TracPilot is installed."
    if [ -n "${TRACPILOT_NO_SETUP:-}" ]; then
        return
    fi
    uv tool update-shell >/dev/null 2>&1 || true
    if (: </dev/tty) 2>/dev/null; then
        echo "Setup starts now. You can stop and run 'tracpilot setup' in a new window later."
        "$tracpilot" setup </dev/tty
    else
        echo "Open a new terminal window and run: tracpilot setup"
    fi
}

main  # nothing runs until the whole script has arrived
