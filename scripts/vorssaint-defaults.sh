#!/usr/bin/env bash

set -euo pipefail

readonly DOMAIN='com.vorssaint.utils'

# A running app can overwrite externally applied preferences when it exits.
# Stop it before writing, and restore it only after all preferences are saved.
uid="$(id -u)"
was_running=false
if pgrep -x -U "$uid" Vorssaint >/dev/null; then
	was_running=true
	osascript -e 'tell application "Vorssaint" to quit' >/dev/null 2>&1 || true
	for ((attempt = 0; attempt < 20; attempt++)); do
		pgrep -x -U "$uid" Vorssaint >/dev/null || break
		sleep 0.1
	done
	if pgrep -x -U "$uid" Vorssaint >/dev/null; then
		pkill -TERM -x -U "$uid" Vorssaint 2>/dev/null || true
		for ((attempt = 0; attempt < 30; attempt++)); do
			pgrep -x -U "$uid" Vorssaint >/dev/null || break
			sleep 0.1
		done
	fi
	if pgrep -x -U "$uid" Vorssaint >/dev/null; then
		echo 'Vorssaint did not quit; preferences were not changed.' >&2
		exit 1
	fi
fi

# Keep Vorssaint focused on the two jobs it replaces on this machine. These
# keys are the stable feature identifiers published by Vorssaint's feature hub.
for feature in mixer soundOutputSwitcher micMute musicBlock monitorPower; do
	defaults write "$DOMAIN" "featureAvailable.$feature" -bool true
done

# ApolloShell owns Keep Awake (with lid closed) and the top notch bar; keep
# Vorssaint's Keep Awake and Dynamic Island off so they do not conflict.
for feature in keepAwake notch; do
	defaults write "$DOMAIN" "featureAvailable.$feature" -bool false
done
defaults write "$DOMAIN" keepAwakeAutoStart -bool false
defaults write "$DOMAIN" clamshellPreferred -bool false
defaults write "$DOMAIN" notchEnabled -bool false
defaults write "$DOMAIN" notchAgentsEnabled -bool false

# Release pmset disablesleep only when Vorssaint itself owned it, and clear
# vorssDisabledSleep fail-closed only after confirming SleepDisabled 0.
vorss_disabled_sleep="$(defaults read "$DOMAIN" vorssDisabledSleep 2>/dev/null || echo 0)"
if [[ "$vorss_disabled_sleep" == "1" ]]; then
	pmset_state="$(pmset -g 2>/dev/null || true)"
	if grep -qE 'SleepDisabled[[:space:]]+1' <<<"$pmset_state"; then
		sudo -n /usr/bin/pmset disablesleep 0 >/dev/null 2>&1 \
			|| sudo -n /usr/bin/pmset -a disablesleep 0 >/dev/null 2>&1 \
			|| true
		pmset_state="$(pmset -g 2>/dev/null || true)"
	fi
	if grep -qE 'SleepDisabled[[:space:]]+0' <<<"$pmset_state"; then
		defaults write "$DOMAIN" vorssDisabledSleep -bool false
	else
		echo 'vorssaint-defaults: SleepDisabled not confirmed 0; run: sudo pmset -a disablesleep 0' >&2
	fi
fi

# Power replaces AirStats: show the useful battery readings directly in the
# menu bar while retaining the full Power panel in Vorssaint.
defaults write "$DOMAIN" menuBarBattery -bool true
defaults write "$DOMAIN" menuBarBatteryTime -bool true
defaults write "$DOMAIN" menuBarBatteryTemperature -bool true
defaults write "$DOMAIN" menuBarPeripheralBattery -bool true

# Sound replaces SoundSource. Per-app mixing is available from the panel; the
# remaining switches enable output cycling, mic mute, and Music launch blocking.
defaults write "$DOMAIN" soundOutputSwitcherEnabled -bool true
defaults write "$DOMAIN" micMuteShortcutEnabled -bool true
defaults write "$DOMAIN" musicBlockEnabled -bool true

# The app reconciles this preference with its ServiceManagement login item on
# launch, so the replacement survives logout and reboot.
defaults write "$DOMAIN" launchAtLoginWanted -bool true

if "$was_running"; then
	open -a Vorssaint
fi

echo 'Vorssaint battery and sound defaults configured'
