#!/usr/bin/env bash
# Run every test group in order and print a summary. Usage: tools/test-all.sh [group ...]
# Groups: rust python js contracts native-browser native-scripts native-checks
set -u
cd "$(dirname "$0")/.." || exit 1
root=$PWD
py=${PYTHON:-$root/.venv/bin/python}
cargo() { command cargo "$1" --locked --manifest-path rust/Cargo.toml "${@:2}"; }  # flags go after the subcommand
rel=${CARGO_TARGET_DIR:-$root/rust/target}/release
bin=$rel/moneyhub
export PYTHONPATH="$root${PYTHONPATH:+:$PYTHONPATH}"
# WebKit asks GLib whether the machine is online. On hosts where NetworkManager says "disconnected" (VMs, containers)
# navigator.onLine is false and the app rightly refuses uploads. Tests never use the real network, so use the plain monitor.
export GIO_USE_NETWORK_MONITOR=${GIO_USE_NETWORK_MONITOR:-base}
out=${OUT:-$(mktemp -d -t plainbook-tests-XXXX)}; mkdir -p "$out"
groups=("$@")
[ ${#groups[@]} -eq 0 ] && groups=(rust python js contracts native-browser native-scripts native-checks)
summary=()

failure_details() {
  # Keep slow or noisy tests from burying later failures. Prefix every line
  # so test output cannot turn into a workflow command on the runner.
  LC_ALL=C awk '
    /^(FAIL|ERROR): / { block=1; used=0 }
    /^========|^Ran [0-9]+ tests? / { block=0 }
    block {
      line = "| " $0 "\n"
      if (used + length(line) > 8192) {
        line = substr(line, 1, 8192 - used) "\n| ... truncated (see full log)\n"
        block=0
      }
      if (total + length(line) > 32700) {
        print "| ... failure details truncated (see full log)"
        exit
      }
      printf "%s", line
      used += length(line)
      total += length(line)
    }
  ' "$1"
}

step() {  # step NAME COMMAND... : run one command, log it, record PASS/FAIL and any test counts
  local name=$1 log=$out/$1.log; shift
  if [ "$group" = native-inventory ]; then printf '%s\n' "$@"; return; fi
  printf '%-34s' "$name"
  if "$@" >"$log" 2>&1; then status=PASS; else status=FAIL; fi
  counts=$(grep -E '^(Ran [0-9]+ tests|OK|FAILED|(#|ℹ) (pass|fail|skipped) [0-9]+|test result:)' "$log" | tr '\n' ' ' | cut -c1-120)
  echo "$status $counts"
  if [ "$status" = FAIL ]; then
    echo "Failed step $name (log in $log)"
    failure_details "$log"
  fi
  if [[ $counts =~ skipped=[1-9] || $counts =~ skipped\ [1-9] ]]; then
    echo "Skipped tests in $name: see $log"
    if [[ -n ${GITHUB_ACTIONS:-} ]]; then echo "::warning::Skipped tests in $name ($counts)"; fi
  fi
  summary+=("$status $name")
}

check() {  # check MODULE FLAGS... : one tools.native_checks module
  local module=$1; shift
  step "check-$module$(printf '%s' "$*" | grep -oE -- '-(parsers|ocr|pipeline)')" "$py" -m tools.native_checks."$module" --reference "$root" "$@" --out "$out/check-$module-$RANDOM.json"
}

for group in "${groups[@]}"; do
  echo "== $group (logs in $out)"
  case $group in
    rust)
      step rust-build cargo build --release --workspace --features workers/bundled
      step rust-build-rebuild-pure cargo build --release -p rebuild --features bundled --bin rebuild-pure
      step rust-test cargo test --workspace --features workers/bundled ;;
    python)
      step python-unittest "$py" -m unittest ;;
    js)
      step js node --test 'tests/js/*.test.mjs' ;;
    contracts)
      step native-contracts "$py" tools/native_contracts.py --reference . --rust "$bin" --out "$out/native-contracts.json" ;;
    native-browser)
      step native-browser-classes env MONEYHUB_TEST_NATIVE_BIN="$bin" "$py" -m unittest tests.test_recurring_ui \
        tests.test_browser_ux.FiguresChromium tests.test_browser_ux.FiguresWebKit tests.test_browser_ux.ConnectionsFakeLink tests.test_browser_ux.FileUploadUI tests.test_browser_ux.SimpleFinSetupUI tests.test_critique_fixes_ui.CritiqueFixesChromium tests.test_critique_fixes_ui.NoWorkerUploadChromium tests.test_spend_tabs_ui.SpendTabsChromium tests.test_bills_total tests.test_assistant_figures tests.test_same_figures tests.test_rivals \
        tests.test_dashboard_ui tests.test_planner_ui tests.test_forms_ui tests.test_bill_form_ui.BillFormChromium tests.test_install_demo.RealProgram ;;
    native-scripts|native-inventory)
      for script in identity permissions; do
        step "native-$script" "$py" "tests/native_$script.py" "$bin" --baseline tests/data/pre-identity.sql
      done
      for script in valuations money_paths alerts transactions long_history bad_rows bank_sync upgrade_bank calendar_goals auth_hardening file_upload setup secrets; do
        step "native-$script" "$py" "tests/native_$script.py" "$bin"
      done
      step native-worth "$py" tests/native_worth.py "$bin" --browser
      for script in csrf publication widgets backup; do
        step "native-$script" "$py" "tests/native_$script.py" "$bin" --out "$out/native-$script.json"
      done
      step native-spending-totals env MONEYHUB_TEST_NATIVE_BIN="$bin" "$py" -m unittest tests.test_spending_totals
      step native-valuations-browser "$py" tests/native_valuations.py "$bin" "$out/valuations-browser"
      step native-money-paths-browser "$py" tests/native_money_paths.py "$bin" --browser
      step native-store "$py" tests/native_store.py "$bin" --kills 10
      step native-csrf-browser "$py" tests/native_csrf_browser.py "$bin" "$out/csrf-browser"
      step native-transactions-ui "$py" tests/native_transactions_ui.py "$bin" "$out/transactions-ui" ;;
    native-checks)
      for module in migrations runtime assets plugins; do check "$module" --rust "$bin"; done
      check sender --rust "$rel/notifier-pure"
      check trial --rust "$rel/notifier-pure"
      check reconcile --rust "$rel/rebuild-pure"
      check sorter --rust "$rel/rebuild-pure"
      check notifier --pure "$rel/notifier-pure"
      check plugin_intake --pure "$rel/platform-pure"
      check intake --pure "$rel/platform-pure"
      check intake --pure "$rel/platform-pure" --parsers
      check intake --pure "$rel/platform-pure" --ocr
      check intake --pure "$rel/platform-pure" --pipeline --rust "$bin" ;;
    *) echo "unknown group: $group"; exit 2 ;;
  esac
done

echo "== summary"
printf '%s\n' "${summary[@]}"
failed=$(printf '%s\n' "${summary[@]}" | grep -c '^FAIL')
echo "$failed failed of ${#summary[@]} steps. A skip is not a pass: check the skipped counts above."
[ "$failed" -eq 0 ]
