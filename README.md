# scan-bot

A Solana meme-token scanner that watches DexScreener and related public market data, applies configurable filters, and can send alerts to Telegram. It also has an optional X (Twitter) heat side-channel.

This public snapshot is a sanitized copy of a personal research project: secrets, bot tokens, webhook URLs, server addresses, inbox data, logs, and private keys have been removed.

## What it does

- Scans newly trending or listed tokens against hard gates (liquidity, volume, age, holder concentration, name collisions, and similar checks).
- Supports several alert tracks, such as a hot list, a more aggressive short-age track, breakout rechecks, and an X-heat path.
- Writes structured alerts that can be delivered through Telegram.
- Includes unit tests for the main filter and review helpers.

## Not included

Production environment files, deploy keys, live webhook endpoints, Telegram tokens, inbox dumps, journals, and server credentials are intentionally omitted.

## Setup

1. Python 3.11+ recommended. Create a virtualenv and install dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

2. Copy `config.yaml` and replace every `YOUR_*` placeholder (Telegram chat id, webhook URLs, API tokens, and similar). Do not commit real secrets.

3. Run the scanner (see `start.sh` and the comments in `config.yaml` for process layout). Point it at your own notification channel.

## License

Personal project, published for portfolio and review. Use at your own risk; meme-token scanning is not financial advice.
