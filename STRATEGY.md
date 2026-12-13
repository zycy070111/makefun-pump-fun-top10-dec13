# Strategy — confirmed-momentum scalper, two tiers

Paper money only, on the house `pumpfun-replay` template (10 SOL,
at most 5 open positions, orders capped at 1% of a curve's real SOL
reserves, ~1.25% fees each side plus a fixed tx fee per order).
Ranked by net PnL; a prize needs net PnL above 0, round trips of at
least 0.01 SOL on at least 20 coins, and drawdown at most 50%.

## Thesis

Most fresh pump.fun coins die within minutes, so the bot never buys a
launch. It buys *confirmation*: a coin whose curve already holds real
SOL (2-30 SOL) and whose last ~1200 slots (~8 minutes) show broad,
one-sided buying. That pattern often has one more leg; the bot takes a
slice of it and leaves fast. Local grading showed the strict pattern
is rare (under 20 distinct coins in the 24h dev window), so a second,
tiny tier keeps breadth up for the 20-coin guardrail without risking
real size on weak signals.

## Tiers

- **Strict** (0.2 SOL): at least 8 distinct buyers, at least 0.2 SOL
  of buys, buy SOL at least 2.2x sell SOL, largest buyer at most 45%
  of buy volume, implied rise over the window roughly 5-60%.
  Re-entry allowed after a 3600-slot cooldown.
- **Loose** (0.021 SOL, fresh mints only, until 80 distinct coins
  traded): at least 3 distinct buyers, buy SOL at least sell SOL,
  implied rise between -20% and +80%. Sized just above the 0.01 SOL
  round-trip bar: breadth insurance, not a bet.

Candidates rank strict-first, then by buy volume x distinct buyers /
sell volume, preferring mints not yet traded; mint string breaks ties.

## Exits (first trigger wins, sell all)

- Take-profit at +70% over cost.
- Hard stop at -22%.
- Trailing give-back: once well in profit, sell if price falls 20%
  from its peak since entry.
- Time stop: held 1200 slots (~8 minutes) without reaching +8%.

## Determinism

No clock, no random, no environment reads. State is a pure function of
the batches seen; identical replays emit identical orders (the local
grader's L1 regrade reproduced the action log byte for byte).
