#!/bin/sh
# Removes TracPilot from this computer.
#   curl -LsSf https://raw.githubusercontent.com/saadshaikh3/tracpilot/main/uninstall.sh | sh
# With options:  ... | sh -s -- --yes --keep-data
set -u

problems=""
problem() { problems="$problems
  - $1"; }

remove_folder() {
    if [ -e "$1" ]; then
        rm -rf "$1" || problem "$1"
    fi
}

ask() {  # needs a terminal; no terminal means no
    printf '%s (y/n) ' "$1"
    read -r answer </dev/tty 2>/dev/null || return 1
    [ "$answer" = y ]
}

main() {
    PATH="$HOME/.local/bin:$PATH"
    export PATH
    case "$(uname -s)" in
        Darwin) config="$HOME/Library/Application Support/tracpilot" ;;
        *) config="${XDG_CONFIG_HOME:-$HOME/.config}/tracpilot" ;;
    esac
    [ -n "${TRACPILOT_HOME:-}" ] && config="$TRACPILOT_HOME/config"
    data=$(sed -n 's/.*"data_dir": "\(.*\)".*/\1/p' "$config/app.json" 2>/dev/null || true)

    if command -v uv >/dev/null 2>&1; then
        PATH="$(uv tool dir --bin):$PATH"
    fi
    finished=1
    if command -v tracpilot >/dev/null 2>&1; then
        if (: </dev/tty) 2>/dev/null; then
            tracpilot uninstall --by-script "$@" </dev/tty
        else
            tracpilot uninstall --by-script "$@"
        fi
        finished=$?
        [ "$finished" -eq 4 ] && return 0  # the answer was no
    else
        case " $* " in
            *" --yes "*) ;;
            *) ask "Remove what is left of TracPilot from this computer?" || return 0 ;;
        esac
    fi
    if [ "$finished" -ne 0 ]; then
        echo "Cleaning up what is left..."
        echo "The browser it downloaded may be left in Playwright's folder, which other programs may use."
        [ -n "$data" ] && echo "Your data is not deleted here. Its folder is: $data"
    fi

    # From here on, everything is checked again, in case the program was broken.
    if [ -n "${TRACPILOT_HOME:-}" ]; then
        remove_folder "$TRACPILOT_HOME"
    elif [ "$(uname -s)" = Darwin ]; then
        launchctl bootout "gui/$(id -u)/com.tracpilot.run" >/dev/null 2>&1
        rm -f "$HOME/Library/LaunchAgents/com.tracpilot.run.plist"
        while security delete-generic-password -s tracpilot >/dev/null 2>&1; do :; done
        remove_folder "$HOME/Library/Application Support/tracpilot"
        remove_folder "$HOME/Library/Logs/tracpilot"
        remove_folder "$HOME/Library/Caches/tracpilot"
    else
        units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
        if [ -e "$units/tracpilot.timer" ] || [ -e "$units/tracpilot.service" ]; then
            systemctl --user disable --now tracpilot.timer >/dev/null 2>&1
            rm -f "$units/tracpilot.timer" "$units/tracpilot.service"
            systemctl --user daemon-reload >/dev/null 2>&1
        fi
        if crontab -l 2>/dev/null | grep -q '# tracpilot$'; then
            crontab -l | grep -v '# tracpilot$' | crontab - || problem "the crontab line"
        fi
        command -v secret-tool >/dev/null 2>&1 && secret-tool clear service tracpilot 2>/dev/null
        remove_folder "${XDG_CONFIG_HOME:-$HOME/.config}/tracpilot"
        remove_folder "${XDG_DATA_HOME:-$HOME/.local/share}/tracpilot"
        remove_folder "${XDG_STATE_HOME:-$HOME/.local/state}/tracpilot"
        remove_folder "${XDG_CACHE_HOME:-$HOME/.cache}/tracpilot"
    fi
    if command -v uv >/dev/null 2>&1 && uv tool list 2>/dev/null | grep -q '^tracpilot '; then
        uv tool uninstall tracpilot || problem "the program: uv tool uninstall tracpilot"
    fi

    if [ -n "$problems" ]; then
        echo "These could not be removed:$problems"
        return 1
    fi
    echo "TracPilot has been removed."
    echo "uv and Claude Code were kept, because other programs may use them."
}

main "$@"
