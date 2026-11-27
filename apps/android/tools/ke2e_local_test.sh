#!/bin/bash
# The Android app's KE2E end to end against the real Kelo server on this machine (no phone, no Docker):
#   1. apps/android/tools/ke2e_local_server.py starts the server (src/assistant, a fake model) behind a proxy that records every byte,
#   2. the app's HTTP stack pairs, signs in, uploads, downloads and follows a reply (Ke2eLocalServerTest, a JVM unit test),
#   3. the proxy's record is checked: no token, no text and no API path crossed in the clear (only /api/e2e/info, plain on purpose).
#
#   apps/android/tools/ke2e_local_test.sh
#
# Needs uv (the server's environment) and JDK 17. Stops what it started, also after a failure.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../../.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/kelo-ke2e.XXXXXX")"
INFO="$WORK/info.json" STOP="$WORK/stop" VERDICT="$WORK/verdict.txt"
SERVER_PID=""

cleanup() {
  touch "$STOP"
  if [ -n "$SERVER_PID" ]; then
    for _ in $(seq 1 50); do kill -0 "$SERVER_PID" 2>/dev/null || break; sleep 0.2; done
    kill "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

(cd "$REPO" && exec uv run python apps/android/tools/ke2e_local_server.py "$INFO" "$STOP" "$VERDICT") &
SERVER_PID=$!
for _ in $(seq 1 300); do [ -s "$INFO" ] && break; kill -0 "$SERVER_PID" 2>/dev/null || { echo "the server did not start" >&2; exit 1; }; sleep 0.2; done
[ -s "$INFO" ] || { echo "the server did not start in 60 s" >&2; exit 1; }

export JAVA_HOME="${KELO_JAVA_HOME:-/opt/homebrew/opt/openjdk@17}"
export KELO_E2E_SERVER_INFO="$INFO"
# Kotlin compiles in the Kotlin daemon with a 4 GiB heap and one Gradle worker, the same as ci.yml (:app:testFullDebugUnitTest).
# 3 GiB ran out of memory in 2 of 2 clean runs, 4 GiB passed 2 of 2: logs/public-ci-fix/heap-measure-results.txt (2026-11-26).
# The in-process strategy was removed: it compiles inside the Gradle JVM, so -Pkotlin.daemon.jvmargs would have no effect.
# The test class lives in the shared module (apps/shared/src/desktopTest, moved there in 48a915f5), so the desktop test task of that module runs it.
RESULTS="$REPO/apps/shared/build/test-results/desktopTest"
TEST_CLASS='chat.kelo.app.core.e2e.Ke2eLocalServerTest'
rm -rf "$RESULTS"
(cd "$REPO/apps/shared" && ./gradlew --no-daemon --console=plain --max-workers=1 -Pkotlin.daemon.jvmargs=-Xmx4g \
  desktopTest --tests "$TEST_CLASS" --rerun)

touch "$STOP"
# A run with no test is a failure, never a pass: the report must name the class, with at least one test and none failed or errored.
python3 -I - "$RESULTS/TEST-$TEST_CLASS.xml" <<'PY' || { echo "KE2E: no passing test report for $TEST_CLASS (zero tests run counts as a failure)" >&2; exit 1; }
import sys, xml.etree.ElementTree as ET
from pathlib import Path
p = Path(sys.argv[1])
if not p.is_file():
    sys.exit(f"no report at {p}")
r = ET.parse(p).getroot()
tests, bad = int(r.get("tests", 0)), int(r.get("failures", 0)) + int(r.get("errors", 0))
print(f"KE2E unit tests run: {tests}, failed or errored: {bad}")
sys.exit(0 if tests >= 1 and bad == 0 else 1)
PY

for _ in $(seq 1 100); do [ -s "$VERDICT" ] && break; sleep 0.2; done
wait "$SERVER_PID" || true
SERVER_PID=""
[ -s "$VERDICT" ] || { echo "no verdict from the recording proxy" >&2; exit 1; }
if [ "$(cat "$VERDICT")" = "ok" ]; then
  echo "KE2E end to end: ok (nothing but ciphertext crossed the recording proxy)"
else
  echo "KE2E end to end FAILED:" >&2; cat "$VERDICT" >&2; exit 1
fi
