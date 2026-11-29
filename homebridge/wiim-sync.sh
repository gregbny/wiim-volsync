#!/bin/sh
# Cmd4 state_cmd: WiiM multiroom sync delay as a "TV" with 3 inputs.
#   input 1 = Table, 2 = Salon, 3 = Film. Turning it off = back to Salon.
# Called by Cmd4 as:  Get <name> <Characteristic>  |  Set <name> <Characteristic> <value>

WIIM_HOST="192.168.1.20"   # IP of your WiiM (to change)
WIIM="https://${WIIM_HOST}/httpapi.asp?command="
TABLE="-1.11"
SALON="-0.87"
FILM="-0.75"

PATH=/usr/local/bin:/usr/bin:/bin

current() {
  curl -sk -m 3 "${WIIM}GetSyncPlayExtraDelay" | sed -n 's/.*"SyncPlayExtraDelay":\([-0-9.]*\).*/\1/p'
}

setdelay() {
  curl -sk -m 3 "${WIIM}SetSyncPlayExtraDelay:$1" >/dev/null
}

# Prints "<input> <exact>": nearest preset, and 1 if the delay matches it exactly.
classify() {
  awk -v v="$1" -v a="$TABLE" -v b="$SALON" -v c="$FILM" 'BEGIN {
    if (v == "") { print "2 0"; exit }
    da = (v-a)^2; db = (v-b)^2; dc = (v-c)^2
    id = 1; d = da
    if (db < d) { id = 2; d = db }
    if (dc < d) { id = 3; d = dc }
    print id, (d < 0.000001 ? 1 : 0)
  }'
}

case "$1" in
  Get)
    set -- "$1" "$2" "$3" $(classify "$(current)")
    case "$3" in
      Active)           echo "$5" ;;
      ActiveIdentifier) echo "$4" ;;
      *)                echo 0 ;;
    esac
    ;;
  Set)
    case "$3" in
      Active)
        { [ "$4" = "0" ] || [ "$4" = "false" ]; } && setdelay "$SALON"
        ;;
      ActiveIdentifier)
        case "$4" in
          1) setdelay "$TABLE" ;;
          2) setdelay "$SALON" ;;
          3) setdelay "$FILM" ;;
        esac
        ;;
    esac
    ;;
esac
exit 0
