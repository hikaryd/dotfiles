#!/bin/sh
# Cisco VPN for the bar. The password travels 1Password -> pipe -> Cisco CLI only:
# never argv, environment or output.
set -eu
VPN=/opt/cisco/secureclient/bin/vpn
# Machine-local: host holds the password-only Cisco profile, item the 1Password item.
CONF="$HOME/.config/cisco-vpn"
LOG="$HOME/Library/Logs/cisco-vpn.log"
LOCK="${TMPDIR:-/tmp}/cisco-vpn.lock"

case "${1:-}" in
connect)
    # Two runs at once would be two corporate logins.
    mkdir "$LOCK" 2>/dev/null || exit 3
    trap 'rmdir "$LOCK"' EXIT
    host=$(cat "$CONF/host")
    item=$(cat "$CONF/item")
    # A wrong or empty password is a failed corporate login, so stop before Cisco is asked.
    password=$(/opt/homebrew/bin/op read "op://Private/$item/password")
    [ -n "$password" ] || exit 1
    # The CLI cannot connect while Cisco's own window holds the client.
    pkill -x "Cisco Secure Client" 2>/dev/null && sleep 1
    : >"$LOG"
    # Empty first line accepts the username Cisco remembers. If Cisco asks for anything more
    # (the one-time-code profile on the same servers), every line it reads, even end of
    # input, counts as a failed attempt, so stdin stays open until the CLI is killed.
    # Only the text from Cisco's own ">>" marker on is logged; a prompt can share the line,
    # and prompts and input must never be.
    # stderr is detached so the lingering sleep does not hold the caller's pipe open.
    { printf '\n%s\n' "$password"; sleep 60; } 2>/dev/null |
        "$VPN" -s connect "$host" 2>&1 |
        sed -ln 's/^.*\(>> .*\)$/\1/p' >>"$LOG" 2>/dev/null &
    tries=0
    until grep -qE 'state: (Подключено|Connected)|Сообщение для аутентификации|Осталось попыток|Не удалось|error:' "$LOG"; do
        tries=$((tries + 1))
        [ "$tries" -lt 40 ] || break
        sleep 1
    done
    pkill -f "$VPN -s connect" 2>/dev/null || true
    grep -qE 'state: (Подключено|Connected)' "$LOG"
    ;;
disconnect)
    "$VPN" -s disconnect >/dev/null 2>&1
    ;;
*)
    exit 2
    ;;
esac
