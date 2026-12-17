#!/usr/bin/env bash
# Accuracy gate: exit 0 = pass; only a deliberate behaviour change may update the checksums.
set -u
cd "$(dirname "$0")/.."
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2' want '$3'"; fail=1; fi; }
sum() { grep -o "checksum [0-9a-f]*" | head -1 | cut -d' ' -f2; }

check "search" "$(cargo run --profile fast -q -p sts2env --example searchprof -- data/bench/mix.json 128 8 64 5 32 2>/dev/null | sum)" c7c502c7a8b1c581
check "search cap" "$(STS2_HP_CAP=1 cargo run --profile fast -q -p sts2env --example searchprof -- data/bench/mix.json 128 8 64 5 32 2>/dev/null | sum)" 8cd577973d9cdd30
check "search exact" "$(STS2_EXACT=0 cargo run --profile fast -q -p sts2env --example searchprof -- data/bench/mix.json 128 8 64 5 32 2>/dev/null | sum)" e1685b41f8a4674c
check "env" "$(cargo run --profile fast -q -p sts2env --example envprof -- data/train/eval.json 256 100 600 2>/dev/null | sum)" e9b382b880745d8c
# observation v3 (feature obs_v3: the v2 bytes + a tail; the stub policy hashes the whole row)
check "search v3" "$(cargo run --profile fast -q -p sts2env --features obs_v3 --example searchprof -- data/bench/mix.json 128 8 64 5 32 2>/dev/null | sum)" b98c0baf75961b17
check "env v3" "$(cargo run --profile fast -q -p sts2env --features obs_v3 --example envprof -- data/train/eval.json 256 100 600 2>/dev/null | sum)" 8904db54f7609d78
if cargo test --profile fast -q -p sts2sim --features obs_v3 --test observe >/dev/null 2>&1; then echo "ok   cargo sts2sim/observe v3"; else echo "FAIL cargo sts2sim/observe v3"; fail=1; fi
# observation v4 (feature obs_v4: the v3 row + the enemy death block; MAX_POTIONS 9, action space 322)
check "search v4" "$(cargo run --profile fast -q -p sts2env --features obs_v4 --example searchprof -- data/bench/mix.json 128 8 64 5 32 2>/dev/null | sum)" 6477656389b311d0
check "env v4" "$(cargo run --profile fast -q -p sts2env --features obs_v4 --example envprof -- data/train/eval.json 256 100 600 2>/dev/null | sum)" 38fc0cca80c0ee8a
# line finders, label runs (potion-subset hook) and a blind / clairvoyant PIMC decision sequence (runs deterministic)
check "finders" "$(cargo run --profile fast -q -p sts2env --example findsum 2>/dev/null | sum)" 3d6f96b41ab9fb76
if cargo test --profile fast -q -p sts2sim --features obs_v4 --test observe >/dev/null 2>&1; then echo "ok   cargo sts2sim/observe v4"; else echo "FAIL cargo sts2sim/observe v4"; fail=1; fi

for t in "sts2diff regression" "sts2sim observe" "sts2sim rng_golden" "sts2sim sync" "sts2env lookahead_cache"; do
  set -- $t
  if cargo test --profile fast -q -p "$1" --test "$2" >/dev/null 2>&1; then echo "ok   cargo $1/$2"; else echo "FAIL cargo $1/$2"; fail=1; fi
done

[ $fail -eq 0 ] && echo "GATE PASS" || echo "GATE FAIL"
exit $fail
