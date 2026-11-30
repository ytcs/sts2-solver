#!/usr/bin/env bash
# Replay every DIR/*.scenario.json `script` (from `finders` LINES=DIR) in the oracle, then diff each trace against the sim.
# Usage: STS2DIFF=<absolute path of a copied sts2diff binary> tools/oracle_lines.sh DIR
set -u
export PATH="$HOME/.dotnet:$PATH"
ROOT=$(cd "$(dirname "$0")/.." && pwd)
D=$(cd "$1" && pwd)
DLL=${ORACLE_DLL:-$ROOT/oracle/combat/bin/Release/net9.0/OracleCombat.dll}
win() { cygpath -m "$1" 2>/dev/null || echo "$1"; }
rm -f "$D"/*.jsonl "$D"/*.done "$D"/*.res "$D"/*.err "$D"/*.error.txt
for f in "$D"/*.scenario.json; do win "$f"; done > "$D/all.list"
dotnet "$(win "$DLL")" batch "$(win "$D/all.list")" --max-steps 4000 --max-rounds 100 > "$D/oracle.out" 2>&1
echo "oracle: $(grep -c '^ok' "$D/oracle.out") ok of $(wc -l < "$D/all.list")"
grep '^ok' "$D/oracle.out" | sed 's|^ok *.*/||; s|\.scenario\.json||' > "$D/results.txt"
grep -v '^ok' "$D/oracle.out" | grep -v 'Sentry\|game:Warn' | head -20
bad=0
for f in "$D"/*.scenario.json; do
  b=${f%.scenario.json}
  [ -f "$b.jsonl" ] || { echo "$(basename "$b"): no trace"; bad=1; continue; }
  out=$("$STS2DIFF" run "$f" "$b.jsonl" --max 4 2>&1) || { echo "$(basename "$b"): $(echo "$out" | tail -6)"; bad=1; }
done
echo "diffed $(ls "$D"/*.jsonl 2>/dev/null | wc -l) traces, $([ $bad = 0 ] && echo 'all match' || echo 'MISMATCHES above')"
exit $bad
