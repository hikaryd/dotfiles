#!/bin/bash
# brew upgrade удаляет старый keg из-под работающего rift. tccd больше не находит его
# бинарник, WindowServer отклоняет события из активного event tap rift, и клики
# с вводом умирают до перезапуска. Запускается launchd через WatchPaths на Cellar/rift.
set -u

label=git.acsandmann.rift
domain="gui/$(id -u)"
exe=/opt/homebrew/opt/rift/Rift.app/Contents/MacOS/rift

running_pid() {
  launchctl print "$domain/$label" 2>/dev/null | awk '$1 == "pid" && $2 == "=" { print $3; exit }'
}

# Первый txt-файл процесса в lsof — его исполняемый файл; inode остаётся и после удаления.
stale() {
  local line inode='' path=''
  while IFS= read -r line; do
    case $line in
      i*) [[ -z $inode ]] && inode=${line#i} ;;
      n*) path=${line#n}; break ;;
    esac
  done < <(/usr/sbin/lsof -a -p "$1" -d txt -Fin 2>/dev/null)
  local current
  current=$(stat -L -f %i "$exe" 2>/dev/null)
  [[ -n $inode && -n $current ]] || return 1
  [[ -e $path ]] || return 0
  [[ $inode != "$current" ]]
}

# Ждём, пока brew переключит opt-ссылку: до этого старый rift ещё «актуален».
for _ in $(seq 360); do
  pid=$(running_pid)
  [[ -n $pid ]] || exit 0
  if [[ -x $exe ]] && stale "$pid"; then
    echo "$(date '+%F %T') rift pid $pid runs a replaced binary; restarting"
    exec launchctl kickstart -k "$domain/$label"
  fi
  pgrep -qf 'Library/Homebrew/brew\.(sh|rb)' || exit 0
  sleep 5
done
