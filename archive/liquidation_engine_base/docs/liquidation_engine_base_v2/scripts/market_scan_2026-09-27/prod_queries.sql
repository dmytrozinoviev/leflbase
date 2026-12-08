\pset pager off
select date_trunc('week',timestamp)::date wk, count(*), sum(case when is_atlas=1 then 1 else 0 end) atlas, round(sum(estimated_profit_usd)::numeric,0) est_profit, round(sum(case when is_atlas=1 then estimated_profit_usd else 0 end)::numeric,0) atlas_profit from missed_liquidations group by 1 order by 1;
select reason, count(*), round(sum(estimated_profit_usd)::numeric,0) p, round(sum(debt_usd)::numeric,0) debt from missed_liquidations where timestamp>'2026-09-15 16:00' group by 1 order by 3 desc nulls last;
select reason, filter_reason, count(*), round(sum(estimated_profit_usd)::numeric,0) p from missed_liquidations where timestamp>'2026-09-15 16:00' and coalesce(is_atlas,0)=0 group by 1,2 order by 4 desc nulls last limit 30;
select timestamp, borrower, collateral_symbol c, debt_symbol d, round(debt_usd::numeric) debt, round(estimated_profit_usd::numeric,1) p, left(competitor,10) comp, left(solver,10) solver, is_atlas a, reason, filter_reason from missed_liquidations where timestamp>'2026-09-15 16:00' order by estimated_profit_usd desc nulls last limit 40;
\pset pager off
\d liq_gate_skips
select count(*), min(timestamp), max(timestamp) from liq_gate_skips;
select date_trunc('day',timestamp)::date d, count(*) from liq_gate_skips where timestamp>'2026-09-10' group by 1 order by 1;
select skip_reason, count(*) from liq_gate_skips where timestamp between '2026-09-15 18:30' and '2026-09-15 20:40' group by 1 order by 2 desc;
\pset pager off
select gate, skip_reason, count(*), count(distinct borrower) b, round(max(profit)::numeric,1) maxp from liq_gate_skips group by 1,2 order by 3 desc limit 25;
select timestamp, left(borrower,10) b, collateral_symbol c, debt_symbol d, round(debt_usd::numeric) debt, round(estimated_profit_usd::numeric,1) p, left(competitor,10) comp, is_atlas a, reason, filter_reason from missed_liquidations where timestamp>'2026-09-19' order by timestamp;
\pset pager off
select left(competitor,10) comp, is_atlas a, count(*), round(sum(estimated_profit_usd)::numeric) prem, round(min(competitor_gas_gwei)::numeric,4) min_g, round(percentile_cont(0.5) within group (order by competitor_gas_gwei)::numeric,4) med_g, round(max(competitor_gas_gwei)::numeric,3) max_g
from missed_liquidations where timestamp between '2026-08-12' and '2026-09-27' and coalesce(filter_reason,'')='' group by 1,2 order by 4 desc nulls last limit 20;
select collateral_symbol, debt_symbol, is_atlas, count(*), round(sum(estimated_profit_usd)::numeric) prem from missed_liquidations where coalesce(filter_reason,'')='' group by 1,2,3 order by 5 desc nulls last limit 20;
select filter_reason, collateral_symbol, count(*), round(sum(estimated_profit_usd)::numeric) prem from missed_liquidations where filter_reason<>'' group by 1,2 order by 4 desc nulls last limit 15;
\pset pager off
-- only rows with G4 router data (post 2026-09-04)
select is_atlas, count(*), round(sum(estimated_profit_usd)::numeric) prem from missed_liquidations where timestamp>'2026-09-04' and coalesce(filter_reason,'')='' group by 1;
select date(timestamp) d, is_atlas, count(*), round(sum(estimated_profit_usd)::numeric) prem from missed_liquidations where timestamp>'2026-09-04' and coalesce(filter_reason,'')='' group by 1,2 order by 1,2;
select case when estimated_profit_usd<10 then 'a <10' when estimated_profit_usd<50 then 'b 10-50' when estimated_profit_usd<200 then 'c 50-200' when estimated_profit_usd<1000 then 'd 200-1k' else 'e 1k+' end bucket, count(*), round(sum(estimated_profit_usd)::numeric) prem, round(percentile_cont(0.5) within group (order by competitor_gas_gwei)::numeric,4) med_gwei from missed_liquidations where timestamp>'2026-09-04' and is_atlas=0 and coalesce(filter_reason,'')='' group by 1 order by 1;
