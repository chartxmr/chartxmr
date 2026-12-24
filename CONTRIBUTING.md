# Contributing

Suggestions and fixes are welcome. The maintainer decides what is merged, and not every proposal will be accepted or answered quickly.

- **Discuss first** anything that changes how a price is calculated, adds or removes a source, or changes the layout. Explain it with numbers from real data.
- **Price math** (`app.py`, `basicswap_pusher.py`, `haveno_book.py`): update About (`dashboard.html`), `/lite` (`app.py`), README.md and BASICSWAP_PUSHER.md in the same commit.
- **No centralized-exchange data**, tracking, analytics, ads or files loaded from other sites. Only totals and summaries leave a node machine, never single offers or maker IDs.
- **The chart:** never limit or reset its log price scale, autoscale or a saved zoom. Bars and candles only. Nothing moves on its own except the loading state and status dot.
- **Layout:** desktop and mobile stay the same. Check every visual change at 320, 375, 390, 430, 820 and 1440 px.
- **Terms, Privacy and API Terms** (`pages/`): a text change needs a new "Effective" date, then `python3 tools/policy_lock.py`.
- **Keep** `.vercelignore` and the `routes` rules in `vercel.json`, the "Source code" links, and the notices in THIRD_PARTY_NOTICES.md. A page that needs a query option must list it in `clean_query()` (`app.py`).
- **Comments** explain what the code does and why. Git holds the history, so no dates or names.
- **Run the tests:** `pip install -r requirements.txt pytest`, then `python3 -m pytest -q`.
- **Never include secrets or personal details.** Commits on GitHub are public and permanent, including the name and email in them. GitHub can hide your email: Settings, Emails, "Keep my email addresses private".

## Suggesting a source

ChartXMR aims to cover as many decentralized Monero markets as it can. To suggest one, open an issue or a pull request with:

- what the market is, and how someone trades native XMR on it without a central custodian;
- a public endpoint, a node anyone can run, or documentation for its API;
- where its terms or its team allow the prices to be read and shown;
- how its price should be read, with a few days of real numbers beside the current sources;
- any connection you have to it.

**Never post an API key in an issue, a pull request or a commit.** If a source needs a key, say so, and the maintainer will arrange it privately ([@chartxmr on X](https://x.com/chartxmr)). Listings are free and can't be bought. Each source is tested first, the maintainer decides, and a source can be removed later if it stops being reliable.

## Rights and rules

By submitting a contribution you confirm that:

- You wrote it, or you have the right to submit it. That includes any rights your employer may hold.
- It contains no code, data or images copied from somewhere that doesn't allow it. Say where any third-party material comes from and what license it has. This also applies to work made with AI tools.
- You license it under AGPL-3.0-only, the same license as the project. You keep your copyright.
- It is lawful, and it doesn't add malware, hidden data collection, or a way around a source's access limits.

Contributions are voluntary and unpaid, and they don't give any role in, or claim on, the project, its name or its donations.

Be civil. The maintainer may close, edit or remove comments and contributions, and may block people who harass others.
