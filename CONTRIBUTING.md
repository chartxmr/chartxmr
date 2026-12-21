# Contributing

Suggestions and fixes are welcome. The maintainer decides what is merged, and not every proposal will be accepted or answered quickly.

- **Discuss first** anything that changes how a price is calculated, adds or removes a source, or changes the layout. Explain it with numbers from real data.
- **No centralized-exchange data**, tracking, analytics, ads or files loaded from other sites.
- **Run the tests:** `pip install -r requirements.txt pytest`, then `python3 -m pytest -q`.
- **Never include secrets or personal details.** Commits on GitHub are public and permanent, including the name and email in them. GitHub can hide your email: Settings, Emails, "Keep my email addresses private".

## Suggesting a source

ChartXMR aims to cover as many decentralized Monero markets as it can. To suggest one, open an issue or a pull request with:

- what the market is, and how someone trades native XMR on it without a central custodian;
- a public endpoint, a node anyone can run, or documentation for its API;
- where its terms or its team allow the prices to be read and shown;
- how its price should be read, with a few days of real numbers beside the current sources;
- any connection you have to it.

**Never post an API key in an issue, a pull request or a commit.** If a source needs a key, say so, and the maintainer will arrange it privately ([@chartxmr](mailto:@chartxmr)). Listings are free and can't be bought. Each source is tested first, the maintainer decides, and a source can be removed later if it stops being reliable.

## Rights and rules

By submitting a contribution you confirm that:

- You wrote it, or you have the right to submit it. That includes any rights your employer may hold.
- It contains no code, data or images copied from somewhere that doesn't allow it. Say where any third-party material comes from and what license it has. This also applies to work made with AI tools.
- You license it under AGPL-3.0-only, the same license as the project. You keep your copyright.
- It is lawful, and it doesn't add malware, hidden data collection, or a way around a source's access limits.

Contributions are voluntary and unpaid, and they don't give any role in, or claim on, the project, its name or its donations.

Be civil. The maintainer may close, edit or remove comments and contributions, and may block people who harass others.
