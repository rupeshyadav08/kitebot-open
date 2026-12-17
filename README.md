# kitebot

A paper-trading bot for the Indian market (NSE), written in Python. It watches Nifty during the day, asks
Claude to judge each setup, and practises trades with **virtual money**. It can use real option prices from
Angel One and send you every trade on Telegram.

> **This is a learning project, not a way to make money.** In our corrected backtest its option strategy
> **lost money** from 2019 to 2026 ([details](#is-it-profitable)). Nothing here is investment advice. Please
> don't trade real money with it.

## What it does

- **smart_bot** (the main bot): buys Nifty options on paper when the price breaks out of the 9:15-9:45 range in
  the direction of the 20-day trend. Claude reviews each setup and the news. Fixed rules in the code control
  size, stop-loss, target and exit time. It also takes a few same-day stock trades.
- **Rule bots**: `stock_momentum`, `etf_momentum`, `rsi2` and `orb`, with a backtester that includes charges.
- **Reports**: a daily log, trade history and optional Telegram messages.
- **Order-code tests**: a pretend broker that misbehaves on purpose (lost replies, part fills, refused stops).

## Install on your computer

You need **Python 3.10 or newer** and **Git**. No API key is needed for the rule bots.

**macOS or Linux**

```bash
git clone https://github.com/rupeshyadav08/kitebot-open.git
cd kitebot-open
bash setup.sh
source .venv/bin/activate
```

**Windows**

```bat
git clone https://github.com/rupeshyadav08/kitebot-open.git
cd kitebot-open
setup.bat
.venv\Scripts\activate
```

Setup creates a private Python environment, installs the packages, creates your `.env` settings file and runs
the tests. All tests should pass.

## Try it without any keys

```bash
python -m kitebot options-check                          # are today's Nifty prices coming in?
python -m kitebot fetch --symbol NIFTYBEES --from 2015-01-01
python -m kitebot backtest --strategy rsi2 --source csv --from 2016-01-01
python -m kitebot paper --strategy stock_momentum        # one paper run; use it after 4 pm on weekdays
python -m kitebot report --mode paper
```

## Run smart_bot (needs a Claude API key)

1. Get a key from the [Claude Console](https://platform.claude.com). API use costs money: our runs used roughly
   $1.50 per trading day. Set a spending limit there.
2. Open `.env` and fill in `ANTHROPIC_API_KEY`.
3. Optional, for real option prices: create a free app at [Angel One SmartAPI](https://smartapi.angelone.in) and
   fill in the four `ANGEL_` lines. Check with `python -m kitebot angel-check`. Without this, option prices are
   only estimates.
4. Optional, for Telegram: make a bot with @BotFather, send it a message, then fill in `TELEGRAM_BOT_TOKEN` and
   `TELEGRAM_CHAT_ID`.
5. During market hours (9:30 to 15:26 IST), run this every 15 minutes:

```bash
python -m kitebot bot-tick
```

After the close:

```bash
python -m kitebot bot-reflect    # Claude reviews the day
python -m kitebot bot-summary    # balance and trades
```

## Run it all day on a small server

For an always-on Ubuntu machine, such as a free cloud VM. It runs on weekdays by itself, on Indian time.

1. **Make your own private copy of this repo**: open [github.com/new/import](https://github.com/new/import), paste
   this repo's address and choose **Private**. The bot saves its memory and trade logs to that copy.
   Don't use a fork: forks of a public repo are public.
2. Create a [fine-grained token](https://github.com/settings/personal-access-tokens/new) for that copy only, with
   **Contents: Read and write**.
3. On the server:

```bash
curl -fsSLO https://raw.githubusercontent.com/rupeshyadav08/kitebot-open/main/vm/setup.sh
less setup.sh        # read it before you run it
bash setup.sh
```

It asks for your keys (most are hidden as you type) and keeps them on that machine, readable only by you.

| To do this | Run this |
|---|---|
| See what it's doing | `tail -f ~/kitebot-cron.log` |
| See the schedule | `crontab -l` |
| **Stop the bot** | `crontab -l \| grep -v kitebot \| crontab -` |

## Keep your keys safe

- Never commit `.env`, and never paste keys into an issue or a chat.
- Broker libraries can write login tokens into logs when a request fails. The server script masks known kinds
  before uploading (`kitebot/redact.py`), but keep your copy private anyway.
- If a key leaks, replace it at the provider. Deleting the file isn't enough, because Git keeps old versions.

## Is it profitable?

**We don't think so.**

- **Paper trading**, 6 Nov to 17 Dec 2026: ₹30,000 became ₹44,477 in 24 trades. Three trades made all of the
  profit, and Nifty was rising.
- **Backtest**, Feb 2019 to Dec 2026, one lot at today's contract size: about **-₹1,16,000** over 699 trades.
- **Search**: we tried 1,410 other option setups on 2019-2023. Two passed our rules, and both lost money on 2024-2026.

**Known flaw:** the option-price formula in this repo (`years_left` in `kitebot/options_bot.py`) spreads time
decay over 24 hours. Real options lose most of it during market hours. In our recorded prices, options used up
about 14.5% of their remaining variance between 9:45 and 15:15, while the formula gives 4.2%. So
`scripts/orb_backtest.py`, and profit figures quoted in code comments, look **better than reality**. The figures
above use a corrected formula, which isn't in this repo yet. Fixing it would be a great first contribution.

## Real orders

Real orders are **off by default**. The repo has code for Zerodha Kite (`kitebot/live.py`) and Angel One
(`kitebot/angel_orders.py`). We never used either with real money: they were tested only against pretend brokers.
A bug could lose more than you expect. If you switch them on, you do so entirely at your own risk, and you are
responsible for your broker's and SEBI's rules.

## Where things are

| Path | What it is |
|---|---|
| `kitebot/brain.py`, `brain_run.py` | smart_bot: rules, Claude prompts and the 15-minute check |
| `kitebot/options_bot.py` | option rules and the price formula |
| `kitebot/strategies.py`, `backtest.py` | rule bots and the backtester |
| `kitebot/risk.py`, `charges.py` | risk limits and Zerodha charges |
| `kitebot/angel_quotes.py` | Angel One prices |
| `kitebot/sim_broker.py`, `live_shadow.py` | pretend broker and practice runs |
| `vm/` | server setup and schedule |
| `tests/` | run with `python -m pytest -q` |

All settings are explained in `.env.example`.

## Contributing

Issues and pull requests are welcome. Please run `python -m pytest -q` first, and never include keys or account
details.

## Latest paper results

<!-- PAPER:START -->
_No runs yet. In your own copy, the bot fills this in after each evening run._
<!-- PAPER:END -->

## License

[MIT](LICENSE). The software comes with no warranty.
