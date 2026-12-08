#!/usr/bin/env bash
# W1 B2: standing-tx probe, then refund everything to the owner.
set -u
cd ~/research/w1b2
K=~/research/data/w1_b2/keys.json
C=0x78d992b66871aab5c7d68e474e301de0a2db2f2a
OWNER=0x567E0065D5Dfa0B00Bd66A2A4916013Dc6d18bC6
~/research/venv/bin/python b2_standing.py run $K "$1" --contract $C --hours "${2:-40}" --tip-gwei 0.05 --max-loss-usd 1.5
rc=$?
echo "--- refund → owner"
~/research/venv/bin/python b2_standing.py refund $K --contract $C --to $OWNER --go
exit $rc
