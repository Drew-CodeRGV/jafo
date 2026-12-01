#!/usr/bin/env bash
# Add a second RTL-SDR that listens to the RGV railroad channels full time (160.4–161.6 MHz).
#
#   bash ~/jafo/scripts/add-rail-rtl.sh            # guided: asks you to plug/unplug dongles
#   bash ~/jafo/scripts/add-rail-rtl.sh --undo     # put the config back the way it was
#
# What it does:
#   1. Gives each RTL its own serial number so the two can't be mixed up after a reboot:
#      the new one becomes JAFORAIL; the existing one ("sky": ADS-B / ACARS / NOAA) keeps its
#      serial if it's already unique, else becomes JAFOSKY1 (dongles ship as 00000001).
#   2. Points readsb, acarsdec and the NOAA monitor at the sky dongle by serial.
#   3. Adds the new RTL to trunk-recorder as a second source with the railroad channels
#      (config/rail-channels-rgv.csv, talkgroups 90161+). The Airspy keeps doing P25.
# Rail calls then flow through the normal pipeline (VAD → transcription → jafo.live).
# Backs up every file it touches (*.bak-railrtl-<time>).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(dirname "$SCRIPT_DIR")"
DATA="${JAFO_DATA:-$(dirname "$REPO")/jafo-data/config}"
ENV_FILE="$REPO/.env"
SKY="${JAFO_SKY_SERIAL:-}"   # empty = keep the existing dongle's serial if it's already unique
RAIL="${JAFO_RAIL_SERIAL:-JAFORAIL}"
TS="$(date +%Y%m%d-%H%M%S)"
RTL_SERVICES="jafo-sdr-timeshare readsb jafo-adsb-serve jafo-acars jafo-noaa"

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
die()  { printf '\n\033[31m%s\033[0m\n' "$*" >&2; exit 1; }
wait_enter() { read -rp "   Press Enter when done… " _ </dev/tty; }
count_rtl() { lsusb | grep -c '0bda:2838' || true; }
# "index serial" for each RTL (rtl_test lists them, then fails to open: that's fine)
list_rtl() { rtl_test -t 2>&1 | sed -n 's/^ *\([0-9][0-9]*\): .*SN: *\(.*\)$/\1 \2/p'; }
set_serial() {  # index serial
  printf 'y\n' | rtl_eeprom -d "$1" -s "$2" >/dev/null 2>&1 || die "rtl_eeprom couldn't write serial $2 to device $1."
}
stop_rtl_users() { sudo systemctl stop $RTL_SERVICES 2>/dev/null || true; sleep 2; }
start_rtl_users() {
  sudo systemctl restart readsb 2>/dev/null || true
  if [ -f "$DATA/timeshare.pause" ]; then echo "   (time-share is paused by sdr-mode.sh; leaving it paused)"
  else sudo systemctl restart jafo-sdr-timeshare 2>/dev/null || true; fi
}
put_env() {  # KEY VALUE
  python3 - "$ENV_FILE" "$1" "$2" <<'PY'
import sys, re
p, k, v = sys.argv[1:]
s = open(p).read() if __import__("os").path.exists(p) else ""
line = f"{k}={v}"
s, n = re.subn(rf"^{re.escape(k)}=.*$", line, s, flags=re.M)
if not n:
    s = s.rstrip("\n") + "\n" + line + "\n"
open(p, "w").write(s)
PY
}

if [ "${1:-}" = "--undo" ]; then
  say "Undo: restoring the newest backups"
  for f in "$DATA/config.json" "$ENV_FILE" /etc/default/readsb; do
    b=$(ls -1t "$f".bak-railrtl-* 2>/dev/null | head -1 || true)
    [ -n "$b" ] && { sudo cp "$b" "$f"; echo "   $f ← $b"; }
  done
  sudo systemctl restart jafo-recorder; start_rtl_users
  echo "Done. Serial numbers on the dongles are left as they are (harmless)."
  exit 0
fi

command -v rtl_eeprom >/dev/null || die "rtl_eeprom not found (sudo apt install rtl-sdr)."
[ -f "$DATA/config.json" ] || die "No trunk-recorder config at $DATA/config.json."
[ -f "$DATA/config.json.bak-sdrmode" ] && die "sdr-mode.sh is in VOICE mode. Run: sudo bash ~/jafo/scripts/sdr-mode.sh auto   then re-run this."

say "Stopping the programs that use the RTL (ADS-B, ACARS, NOAA)…"
stop_rtl_users

have=$(list_rtl)
if echo "$have" | grep -q " $RAIL\$" && [ "$(echo "$have" | wc -l)" = "2" ]; then
  SKY=${SKY:-$(echo "$have" | awk -v r="$RAIL" '$2!=r{print $2}')}
  say "Both dongles already have their serials ($SKY, $RAIL). Skipping the plug/unplug steps."
else
  say "Step 1 of 3 — the EXISTING dongle"
  echo "   Leave ONLY your existing RTL-SDR plugged in (unplug the new one if it's in)."
  wait_enter
  [ "$(count_rtl)" = "1" ] || die "I see $(count_rtl) RTL dongles. Exactly one should be plugged in."
  cur=$(list_rtl | awk 'NR==1{print $2}')
  [ "$cur" = "$RAIL" ] && die "This dongle already reads $RAIL (the rail serial). Plug in the other one."
  if [ -z "$SKY" ] && [ -n "$cur" ] && [ "$cur" != "00000001" ]; then SKY="$cur"; echo "   Keeping its serial: $SKY"
  else SKY="${SKY:-JAFOSKY1}"; if [ "$cur" = "$SKY" ]; then echo "   Already $SKY."; else set_serial 0 "$SKY"; echo "   Serial $cur → $SKY"; fi; fi

  say "Step 2 of 3 — the NEW dongle"
  echo "   Unplug the existing RTL, and plug in ONLY the new one."
  wait_enter
  [ "$(count_rtl)" = "1" ] || die "I see $(count_rtl) RTL dongles. Exactly one (the new one) should be plugged in."
  cur=$(list_rtl | awk 'NR==1{print $2}')
  [ "$cur" = "$SKY" ] && die "This one reads $SKY, so it's the existing dongle. Swap them and re-run."
  set_serial 0 "$RAIL"; echo "   Serial $cur → $RAIL"

  say "Step 3 of 3 — both"
  echo "   Now plug BOTH dongles in (the new serials take effect when they're re-plugged)."
  echo "   Rail dongle → the antenna feed for VHF (discone/splitter). Sky dongle → as before."
  wait_enter
  have=$(list_rtl)
  echo "$have" | grep -q " $SKY\$"  || die "Can't see $SKY. Re-plug the existing dongle and re-run (it'll skip done steps)."
  echo "$have" | grep -q " $RAIL\$" || die "Can't see $RAIL. Re-plug the new dongle and re-run."
  echo "   Found: $(echo "$have" | awk '{print $2}' | xargs)"
fi

say "Pointing ADS-B, ACARS and NOAA at $SKY…"
cp "$ENV_FILE" "$ENV_FILE.bak-railrtl-$TS"
put_env JAFO_ACARS_RTL_INDEX "$SKY"
put_env JAFO_NOAA_RTL_INDEX "$SKY"
if [ -f /etc/default/readsb ]; then
  sudo cp /etc/default/readsb "/etc/default/readsb.bak-railrtl-$TS"
  sudo sed -i -E "s/--device [^ \"]+/--device $SKY/" /etc/default/readsb
fi

say "Adding the rail RTL to trunk-recorder…"
cp "$REPO/config/rail-channels-rgv.csv" "$DATA/rail-channels-rgv.csv"
cp "$DATA/config.json" "$DATA/config.json.bak-railrtl-$TS"
python3 - "$DATA/config.json" "$DATA/rail-channels-rgv.csv" "$RAIL" <<'PY'
import json, sys
p, chans, serial = sys.argv[1:]
c = json.load(open(p))
dev = f"rtl={serial}"
c["sources"] = [s for s in c["sources"] if s.get("device") != dev]
c["sources"].append({
    "_comment": "RTL-SDR (serial %s) on the VHF rail band, full time. 2.4 MS/s centred 160.98 MHz covers 159.8-162.2 MHz." % serial,
    "center": 160980000, "rate": 2400000, "error": 0, "gain": 40, "analogRecorders": 6,
    "digitalRecorders": 0, "driver": "osmosdr", "device": dev, "modulation": "fm"})
c["systems"] = [s for s in c["systems"] if s.get("shortName") != "rgvrail"]
c["systems"].append({
    "shortName": "rgvrail", "type": "conventional", "channelFile": chans, "modulation": "fm",
    "squelch": -50, "audioArchive": True, "callLog": True, "minDuration": 1, "talkgroupDisplayFormat": "id_tag",
    "_comment": "RGV railroad, conventional FM (UP Brownsville Sub, Rio Valley Switching, AAR 97). Raise squelch if noise records."})
json.dump(c, open(p, "w"), indent=2)
print("   config.json: source", dev, "+ system rgvrail")
PY

say "Restarting…"
sudo systemctl restart jafo-recorder
start_rtl_users
sleep 12
if sudo journalctl -u jafo-recorder --since "-20 sec" --no-pager | grep -q "rgvrail"; then
  echo "   trunk-recorder is monitoring the rail channels:"
  sudo journalctl -u jafo-recorder --since "-20 sec" --no-pager | grep -o "Monitoring conventional channel: 16[0-9.]* MHz Talkgroup: [0-9]*" | sed 's/^/     /'
else
  echo "   ⚠ trunk-recorder didn't mention rgvrail. Check: sudo journalctl -u jafo-recorder -n 80"
  echo "     To roll back: bash ~/jafo/scripts/add-rail-rtl.sh --undo"
fi
bash "$REPO/scripts/sdr-mode.sh" status | tail -1
say "Done. Rail calls will appear in the Radio feed as 'Rail - RGV' when trains talk."
echo "   Too much noise recorded? Raise \"squelch\" for rgvrail in $DATA/config.json (e.g. -45) and restart jafo-recorder."
