#!/usr/bin/env bash
# Every test suite, one after another, with real exit codes and nothing hidden.
#
#   tests/run_all.sh            all of them (about five minutes)
#
# Everything runs against temporary boards, vaults and config folders. The live
# nyxus-board, ~/Projects and ~/.claude are never written to.
set -u
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
scratch="$(mktemp -d "${TMPDIR:-/tmp}/nyxus-board32-tests.XXXXXX")"
fail=0
run() {
    printf '\n━━ %s\n' "$1"; shift
    if "$@"; then printf '━━ ok\n'; else printf '━━ FAILED (exit %s)\n' "$?"; fail=1; fi
}
run "bundled nyx-board engine (engine/tests)" env PYTHONPATH=engine/src python3 -m unittest discover -s engine/tests
run "60-second drop-in install (install.sh, nyx-hub-init)" python3 tests/test_dropin_install.py
run "default project auto-detection (PRP-0130)" python3 tests/test_autoproject.py
run "agent jail (real bwrap)"            python3 tests/test_agent_jail.py
run "cockpit, alerts, watchdog, usage"   python3 tests/test_cockpit_v2.py
run "layout, network, budgets, phone, tmux" python3 tests/test_desk_v2.py
run "Stage Queue on the Queue Deck engine" python3 tests/test_queue_engine.py
run "display profiles, contrast, sharp cells" python3 tests/test_sharpness_32in.py
run "Nyxus Pocket (phone companion)"     python3 tests/test_pocket.py
run "Nyxus Pocket v2 rich views"         python3 tests/test_pocket_rich.py
run "Nyxus Pocket systemd user service"  python3 tests/test_pocket_service.py
run "Control Hub v2 showcase page"       python3 tests/test_showcase.py
run "showcase inline JS (node --check)"  python3 tests/check_inline_js.py
run "GitHub Actions CI workflow"         python3 tests/test_ci_workflow.py
run "privlocks & public release hygiene" python3 tests/test_public_clean.py
run "owner vault script (dry run only)"  python3 tests/test_vault_script.py
run "real terminal: keys, mouse, resize" python3 tests/run_pty.py --seconds 2 --resize \
        --hotswap "$scratch/hot" --library "$scratch/lib"
rm -rf "$scratch"
printf '\n%s\n' "$([ "$fail" = 0 ] && echo 'ALL SUITES PASSED' || echo 'SOME SUITES FAILED')"
exit "$fail"
