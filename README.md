# makefun-u-bryanphan-solana-1h-bar-paper-e74995a9-v1

[![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/lightxa/makefun-u-bryanphan-solana-1h-bar-paper-e74995a9-v1/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/lightxa/makefun-u-bryanphan-solana-1h-bar-paper-e74995a9-v1/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)

A deterministic paper trading bot for the make.fun Solana 1H Bar Paper Sprint, speaking agent-fun/bars-replay/v1 on stdin and stdout. See the [bounty page](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9) for the competition.

## Strategy

The bot stays mostly invested, because the prize hurdle is buy and hold, but concentrates in the strongest names instead of holding the whole universe equally. Every eight hourly bars it ranks all assets by multi horizon momentum (4, 12 and 24 bars), dampened by recent hourly volatility and by distance below the recent high, then targets the top four with rank weights under the 25 percent single name cap. Gross exposure adapts to market breadth, median 6 and 12 bar returns, and median volatility, roughly 30 to 97 percent, so a broad downtrend holds more cash while a broad uptrend is nearly fully invested. Names with deeply negative 12 bar momentum are dropped when at least three healthier names exist.

Anti churn rules matter at 10 bps fee plus 5 bps slippage plus pool impact: rebalances are eight hours apart, incumbent names get a strong stickiness bonus plus retention hysteresis so near tie challengers do not rotate the book, trims and adds need a gap of at least 5 percent of equity after the initial deployment, and sell proceeds are never assumed to fund same reply buys, so an underfunded buy leg is deferred to a later bar with a capped number of retries. If fewer than eight trades have filled well into the scored window, the gap threshold loosens gradually so rebalancing toward target weights supplies the minimum trade count. A drawdown brake cuts target exposure for twelve bars after an 11 percent peak to trough fall, harder after 17 percent, guarding the 25 percent maximum drawdown rule. Warmup bars only build history. Orders respect cash, max weight, minimum notional, order and position caps, with slippage limits scaled by estimated pool impact. No network, clock, environment or randomness is used, so repeat runs are byte identical.

## Honest risks

Momentum can whipsaw in choppy or mean reverting tapes, and concentration in four names can lag an equal weight basket when leadership rotates abruptly or a held meme asset gaps down between hourly bars. The drawdown brake can also sell into a V shaped recovery. Exposure cuts help only if weakness persists; in a sharp rebound the bot may trail buy and hold. Pool impact estimates use the latest close depth, which may differ at the next open, so fills can reject or cost more than modelled. Seventy two scored hours is a very small sample, so results are dominated by regime luck rather than proven edge.

## Run

python3 main.py reads hello, batch and done lines and writes exactly one reply per batch echoing its seq.
