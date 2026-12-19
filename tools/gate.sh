#!/usr/bin/env bash
# Accuracy gate: exit 0 = pass; only a deliberate behaviour change may update the checksums.
set -u
cd "$(dirname "$0")/.."
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2' want '$3'"; fail=1; fi; }
sum() { grep -o "checksum [0-9a-f]*" | head -1 | cut -d' ' -f2; }

check "search" "$(cargo run --profile fast -q -p sts2 --example searchprof -- data/bench/mix.json 128 8 64 5 32 2>/dev/null | sum)" 6477656389b311d0
check "env" "$(cargo run --profile fast -q -p sts2 --example envprof -- data/train/eval.json 256 100 600 2>/dev/null | sum)" 6dc8af21a558d940

for t in observe rng_golden sync regression lookahead_cache macro_run; do
  if cargo test --profile fast -q -p sts2 --test "$t" >/dev/null 2>&1; then echo "ok   cargo sts2/$t"; else echo "FAIL cargo sts2/$t"; fail=1; fi
done

[ $fail -eq 0 ] && echo "GATE PASS" || echo "GATE FAIL"
exit $fail
