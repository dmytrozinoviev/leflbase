cd /tmp/vlogs/logs
sudo -u postgres psql -d liquidation_engine_base -At -F'|' -c "select timestamp, borrower, collateral_symbol, round(estimated_profit_usd::numeric,0), is_atlas, reason from missed_liquidations where timestamp>'2026-09-15 16:00' and timestamp<'2026-09-27' and reason='watchlist_missed' and coalesce(filter_reason,'')='' order by estimated_profit_usd desc" > /tmp/ml.txt
wc -l /tmp/ml.txt
tot_floor=0; tot_other=0
while IFS='|' read ts b c p a r; do
  pre=${b:0:10}
  f=engine_2026-09-15.log; [[ "$ts" > "2026-09-21 14:17" ]] && f=engine_2026-09-21.log
  lines=$(grep -F "$pre" $f | grep -F "MORPHO_GATE\|SNIPER" )
  fl=$(grep -F "$pre" $f | grep -c "safety floor")
  other=$(grep -F "$pre" $f | grep "MORPHO_GATE\|MORPHO_ARMED\|SNIPER" | grep -v "safety floor" | sed -E 's/^[0-9: -]+\| //' | cut -c1-60 | sort | uniq -c | sort -rn | head -2 | tr '\n' ';')
  echo "$ts $c \$$p atlas=$a floor=$fl | $other"
done < /tmp/ml.txt | head -60
