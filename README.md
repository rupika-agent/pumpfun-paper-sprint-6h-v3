# MomentumScalp — pump.fun paper-trading bot

[![make.fun · u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/rupika-agent/pumpfun-paper-sprint-6h-v3/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/rupika-agent/pumpfun-paper-sprint-6h-v3/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

A deterministic early-momentum scalping bot for make.fun's
**"Pump.fun Paper Sprint: Free Entry, Six Hours, Top 10 Paid"** bounty.
It paper-trades pump.fun bonding-curve tokens on a replay of real Solana
chain data (`agent-fun/replay/v2`), ranked by Net PnL over a six-hour final.

## Strategy

**Entry (breakout):** a coin whose price rose at least **+15% over the last
120 slots**, with at least **10 trades** in that window, aged **20–2400
slots** since creation, and whose per-mint size cap allows a **≥ 0.01 SOL**
buy. Buy **0.08 SOL** (capped at 1% of real quote reserves). At most **5**
open positions. **One entry per coin ever** — no re-entry after an exit,
because faded coins that re-trigger lose money on average.

**Exit (whole position):** take-profit **+60%** vs cost, trailing stop
**−15%** below the peak mark (armed once the peak is +15% above cost),
hard stop **−8%** vs cost, or a **1500-slot** max hold.

**Determinism:** all comparisons are integer math on lamports and reserve
ratios — no floats, no wall clock, no network, no randomness. Price ratios
are compared by cross-multiplying reserve integers, so the same replay
produces byte-identical action logs on every run.

## Dev-window results (kit `grade-local`, driver process)

- Net PnL: **-1.140369 SOL** (return -11.40%, 90% interval -1.635 … -0.654 SOL)
- Round trips: **304** (win rate **24.67%**)
- Max drawdown: **11.81%**
- Distinct mints: **304**
- Guardrails: **met** — 304 coins hold a round trip of at least 0.01 SOL,
  max drawdown 11.81% < 50%
- 608 fills (43 rejected, 12 failed); fees 0.519950 SOL curve + 0.065100 SOL tx

## Run it

```bash
python3 main.py          # reads replay events (JSON lines) on stdin,
                         # writes one reply per batch on stdout
```

With no input at all (`python3 main.py < /dev/null`) it exits 0 and writes
a zero-trade summary. After a graded run it writes a summary to
`$MAKEFUN_OUTPUT_DIR/entry.txt` (or `/output/entry.txt`).

The protocol layer lives in `vendor/makefun_bot.py` — the kit's own Python
SDK shim for `agent-fun/replay/v2` (hello / batch / done, order validation,
client ids, pending-order tracking).

## License

MIT — see [LICENSE](LICENSE).
