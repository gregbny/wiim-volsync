#!/bin/sh
# Cmd4 state_cmd for the "Sync WiiM" TV: each TV input is a preset of the wiim-volsync app.
#   Input N = preset N (in the app's order). Turning the TV off = back to the default preset.
#   Presets (names, delays, balances) are read from the app; the last copy is kept in
#   wiim-sync.cache so the TV keeps working when the app is down.
# Called by Cmd4 as:  Get <name> <Characteristic>  |  Set <name> <Characteristic> <value>
#   <name> is the TV's name, or "SyncWiiM Input N" for input N.

APP="http://192.168.1.20:8089"   # wiim-volsync app (to change)
WIIM_HOST="192.168.1.20"         # IP of your WiiM (to change)

WIIM="https://${WIIM_HOST}/httpapi.asp?command="
CACHE="$(dirname "$0")/wiim-sync.cache"
PATH=/usr/local/bin:/usr/bin:/bin

presets() {
  # Lines: "default <n>" then "<n>|<delay>|<balance>|<name>"
  tmp="$CACHE.$$"
  if curl -sf -m 2 "$APP/api/presets.txt" -o "$tmp" && grep -q '|' "$tmp"; then
    mv "$tmp" "$CACHE"
  else
    rm -f "$tmp"
  fi
  if [ -s "$CACHE" ]; then cat "$CACHE"; else printf 'default 1\n1|-0.870||Salon\n'; fi
}

field() {  # field <n> <column: 2=delay 3=balance 4=name>
  presets | awk -F'|' -v n="$1" -v c="$2" '$1 == n { print $c }'
}

current() {
  curl -sk -m 3 "${WIIM}GetSyncPlayExtraDelay" | sed -n 's/.*"SyncPlayExtraDelay":\([-0-9.]*\).*/\1/p'
}

# Prints "<n> <exact>": nearest preset, and 1 if the delay matches it exactly.
classify() {
  presets | awk -F'|' -v v="$1" '
    $1 ~ /^[0-9]+$/ { d = (v - $2)^2; if (best == "" || d < bd) { best = $1; bd = d } }
    END { if (v == "" || best == "") print "1 0"; else print best, (bd < 0.000001 ? 1 : 0) }'
}

apply() {  # apply <n>: delay, then balance if the preset has one
  delay=$(field "$1" 2)
  [ -n "$delay" ] || return
  curl -sk -m 3 "${WIIM}SetSyncPlayExtraDelay:$delay" >/dev/null
  balance=$(field "$1" 3)
  [ -n "$balance" ] && curl -sk -m 3 "${WIIM}setChannelBalance:$balance" >/dev/null
  # The app loads the preset's EQ as soon as it sees the new delay.
}

ACTION="$1"; DEVICE="$2"; CHAR="$3"; VALUE="$4"
case "$DEVICE" in
  *" Input "*) input="${DEVICE##* }" ;;
  *)           input="" ;;
esac

case "$ACTION" in
  Get)
    if [ -n "$input" ]; then
      name=$(field "$input" 4)
      case "$CHAR" in
        ConfiguredName|Name) echo "${name:-Position $input}" ;;
        IsConfigured)        [ -n "$name" ] && echo 1 || echo 0 ;;
        CurrentVisibilityState|TargetVisibilityState) [ -n "$name" ] && echo 0 || echo 1 ;;
        Identifier)          echo "$input" ;;
        *)                   echo 0 ;;
      esac
    else
      set -- $(classify "$(current)")
      case "$CHAR" in
        Active)           echo "$2" ;;
        ActiveIdentifier) echo "$1" ;;
        *)                echo 0 ;;
      esac
    fi
    ;;
  Set)
    [ -n "$input" ] && exit 0   # input renames from the Home app are ignored: rename in the app
    case "$CHAR" in
      Active)
        { [ "$VALUE" = "0" ] || [ "$VALUE" = "false" ]; } && apply "$(presets | sed -n 's/^default //p')"
        ;;
      ActiveIdentifier)
        apply "$VALUE"
        ;;
    esac
    ;;
esac
exit 0
