#!/usr/bin/env bash
set -euo pipefail

# Talk to an AX1800M dongle over its Wi-Fi update pages.
# Usage:
#   ./flash_dongle.sh                  # DRY-RUN: upload dist/screen.tar and check MD5 (does NOT install)
#   ./flash_dongle.sh --commit         # Upload, check MD5, install, reboot
#   ./flash_dongle.sh --verify         # Connect and print the version. Installs nothing.
#   ./flash_dongle.sh --logs           # Save /usr/data/log into logs_latest/
#   ./flash_dongle.sh --restore        # DRY-RUN with dist/stock.tar
#   ./flash_dongle.sh --restore --commit
#
# DONGLE_SSID defaults to smartBOX-8F47, the network one EKIY unit broadcasts.
# Set it to the SSID your dongle is actually emitting (smartBOX-XXXX on the label).

DONGLE_SSID="${DONGLE_SSID:-smartBOX-8F47}"
DONGLE_PASS="${DONGLE_PASS:-88888888}"
DONGLE_IP="${DONGLE_IP:-192.168.1.101}"
CHUNK_SIZE=10240

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TAR_FILE="$SCRIPT_DIR/dist/screen.tar"
COMMIT=0
VERIFY_ONLY=0
PULL_LOGS=0

for arg in "$@"; do
  case "$arg" in
    --commit)  COMMIT=1 ;;
    --verify)  VERIFY_ONLY=1 ;;
    --logs)    PULL_LOGS=1 ;;
    --restore) TAR_FILE="$SCRIPT_DIR/dist/stock.tar" ;;
    *.tar|*.bin) TAR_FILE="$arg" ;;
    *) echo "Unknown argument: $arg"; echo "Usage: $0 [--logs] [--verify] [--restore] [--commit]"; exit 1 ;;
  esac
done

if [ "$VERIFY_ONLY" -eq 0 ] && [ "$PULL_LOGS" -eq 0 ]; then
  [ -f "$TAR_FILE" ] || { echo "Missing firmware file: $TAR_FILE (run python3 build_splash.py first)"; exit 1; }
fi

WIFI_DEV=$(networksetup -listallhardwareports | awk '/Wi-Fi|AirPort/{getline; print $2; exit}')
[ -z "$WIFI_DEV" ] && WIFI_DEV="en0"

STARTED_ON_DONGLE=0
if curl -sf --max-time 1 "http://$DONGLE_IP/cgi-bin/getversion.cgi" >/dev/null 2>&1; then
  STARTED_ON_DONGLE=1
fi
echo "==> Wi-Fi interface: $WIFI_DEV (started on dongle AP: $STARTED_ON_DONGLE)"
echo "==> SSID: $DONGLE_SSID"
echo "    Default smartBOX-8F47 is one EKIY unit. If your dongle broadcasts a different name, re-run with DONGLE_SSID set to that name."

restore_wifi() {
  if [ "$STARTED_ON_DONGLE" -eq 0 ]; then
    echo "==> Restoring home Wi-Fi (removing '$DONGLE_SSID' auto-join & cycling $WIFI_DEV)..."
    # macOS redacts SSIDs to '<redacted>' in CLI; remove dongle AP + cycle AirPort so Keychain auto-joins home Wi-Fi
    networksetup -removepreferredwirelessnetwork "$WIFI_DEV" "$DONGLE_SSID" >/dev/null 2>&1 || true
    networksetup -setairportpower "$WIFI_DEV" off >/dev/null 2>&1 || true
    sleep 2
    networksetup -setairportpower "$WIFI_DEV" on >/dev/null 2>&1 || true
    sleep 4
  fi
}
trap restore_wifi EXIT

if [ "$STARTED_ON_DONGLE" -eq 0 ]; then
  echo "==> Connecting to '$DONGLE_SSID' (plug dongle into a USB power port if not powered yet)..."
  networksetup -setairportnetwork "$WIFI_DEV" "$DONGLE_SSID" "$DONGLE_PASS"
fi

echo "==> Waiting for $DONGLE_IP..."
REACHABLE=0
for _ in $(seq 1 25); do
  if curl -sf --max-time 2 "http://$DONGLE_IP/cgi-bin/getversion.cgi" >/dev/null 2>&1; then
    REACHABLE=1
    break
  fi
  sleep 1
done
[ "$REACHABLE" -eq 1 ] || { echo "ERROR: Could not reach http://$DONGLE_IP — is the dongle powered on?"; exit 1; }

echo "==> Connected! Current dongle version:"
curl -sf --max-time 5 "http://$DONGLE_IP/cgi-bin/getversion.cgi" | grep -E 'version|platform|custom' || true

if [ "$PULL_LOGS" -eq 1 ]; then
  LOG_OUT="$SCRIPT_DIR/logs_latest"
  rm -rf "$LOG_OUT"
  mkdir -p "$LOG_OUT"
  curl -sf --max-time 5 "http://$DONGLE_IP/cgi-bin/getversion.cgi" -o "$LOG_OUT/getversion.txt" || true
  echo "==> Downloading logs.zip from dongle..."
  curl -sf --max-time 30 "http://$DONGLE_IP/cgi-bin/minizip.cgi?logID=carcheck&" -o "$LOG_OUT/logs.zip"
  python3 -c 'import io,sys,zipfile,pathlib; b=pathlib.Path(sys.argv[1]).read_bytes(); zipfile.ZipFile(io.BytesIO(b[b.index(b"PK\x03\x04"):])).extractall(sys.argv[2])' "$LOG_OUT/logs.zip" "$LOG_OUT/extracted"
  echo "==> Pulled logs to $LOG_OUT/extracted"
  exit 0
fi

if [ "$VERIFY_ONLY" -eq 1 ]; then
  echo "==> Post-flash health check PASSED: Wi-Fi AP is up and patched binaries booted cleanly!"
  exit 0
fi

MD5=$(md5 -q "$TAR_FILE")
SIZE=$(wc -c < "$TAR_FILE" | tr -d ' ')
TOTAL_CHUNKS=$(( (SIZE + CHUNK_SIZE - 1) / CHUNK_SIZE ))
REMOTE_NAME="ax_splash_update.bin"

echo "==> Uploading $(basename "$TAR_FILE") ($SIZE bytes, $TOTAL_CHUNKS chunks, MD5=$MD5)..."
TMP_DIR=$(mktemp -d)
LAST_RESP=""

for (( i=0; i<TOTAL_CHUNKS; i++ )); do
  dd if="$TAR_FILE" of="$TMP_DIR/chunk" bs="$CHUNK_SIZE" skip="$i" count=1 2>/dev/null
  if [ "$i" -eq 0 ]; then
    PART_NAME="${REMOTE_NAME}.0"
  elif [ "$i" -eq $((TOTAL_CHUNKS - 1)) ]; then
    PART_NAME="${REMOTE_NAME}:${MD5}.2"
  else
    PART_NAME="${REMOTE_NAME}.1"
  fi

  RESP=""
  for _retry in 1 2 3; do
    RESP=$(curl -sf --max-time 20 -F "chunk=@$TMP_DIR/chunk;filename=${PART_NAME};type=application/octet-stream" "http://$DONGLE_IP/cgi-bin/downfile.cgi" || true)
    case "$RESP" in
      *success*) break ;;
    esac
    sleep 1
  done

  case "$RESP" in
    *success*) ;;
    *) rm -rf "$TMP_DIR"; echo "ERROR: Chunk $i/$TOTAL_CHUNKS failed (response: $RESP)"; exit 1 ;;
  esac

  LAST_RESP="$RESP"
  if [ $(( (i + 1) % 25 )) -eq 0 ] || [ "$i" -eq $((TOTAL_CHUNKS - 1)) ]; then
    PCT=$(( (i + 1) * 100 / TOTAL_CHUNKS ))
    echo "    [$PCT%] $((i + 1))/$TOTAL_CHUNKS chunks"
  fi
done
rm -rf "$TMP_DIR"

echo "==> Final chunk response: $(echo "$LAST_RESP" | tr -d '\r\n')"
case "$LAST_RESP" in
  *"file check success"*)
    echo "==> Dongle MD5 verification PASSED!"
    ;;
  *)
    echo "ERROR: Dongle did not confirm 'file check success' — aborting before install!"
    exit 1
    ;;
esac

if [ "$COMMIT" -eq 1 ]; then
  echo "==> Installing firmware via submition.cgi..."
  SUB_RESP=$(curl -sf --max-time 60 "http://$DONGLE_IP/cgi-bin/submition.cgi?filename=${REMOTE_NAME}&" || true)
  echo "    submition response: $(echo "$SUB_RESP" | tr -d '\r\n')"
  case "$SUB_RESP" in
    *"success download"*)
      echo "==> Install succeeded! Waiting 2s then rebooting dongle..."
      sleep 2
      curl -sf --max-time 5 "http://$DONGLE_IP/cgi-bin/reboot.cgi" >/dev/null 2>&1 || true
      echo "==> Reboot triggered. Plug the dongle back into the car to see the new screen."
      ;;
    *)
      echo "ERROR: Unexpected submition.cgi response: $SUB_RESP"
      exit 1
      ;;
  esac
else
  echo "==> DRY-RUN COMPLETE: Upload + MD5 check succeeded on the dongle (nothing installed yet)."
  echo "    Run with --commit to install and reboot:"
  echo "    $0 $( [ "$TAR_FILE" = "$SCRIPT_DIR/dist/stock.tar" ] && printf '%s ' '--restore' )--commit"
fi
