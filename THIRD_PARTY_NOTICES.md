# Third-party notices

## TradingView Lightweight Charts™

`static/lightweight-charts-5.0.8.js` is TradingView Lightweight Charts™ v5.0.8,
licensed under the Apache License 2.0. The full text is in [LICENSES/Apache-2.0.txt](LICENSES/Apache-2.0.txt).

Attribution notice (from the library's NOTICE file):

    TradingView Lightweight Charts™
    Copyright (c) 2025 TradingView, Inc. https://www.tradingview.com/

The site links to https://www.tradingview.com/ from About ("Charts by TradingView
Lightweight Charts™"), as the library's license asks. The chart's own attribution logo
stays off (attributionLogo: false); the About line is the attribution. In the
embeddable chart (`pages/embed.html`) the same line opens from "Reference only".

## Geist and Geist Mono

`static/fonts/` holds Geist and Geist Mono under the SIL Open Font License 1.1; the license
texts sit next to the font files.

## Lucide

Several icons drawn inline in `dashboard.html` come from Lucide (https://lucide.dev), ISC License:

    Copyright (c) 2026 Lucide Icons and Contributors

    Permission to use, copy, modify, and/or distribute this software for any
    purpose with or without fee is hereby granted, provided that the above
    copyright notice and this permission notice appear in all copies.

    THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
    WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
    MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
    ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
    WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
    ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
    OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

## Software the setup scripts download

The scripts in `deploy/` download and build Bisq and Haveno (RetoSwap), both AGPL-3.0,
from their own repositories. That code is not included here. `pi-nodao-patch.sh` changes
two lines of Bisq's source on the machine it runs on.

## Data

`static/bisq-history.json` holds daily figures calculated from Bisq's public trade history.
No ownership is claimed over the underlying trade data. The Monero symbol is used only to
identify the asset.

Foreign exchange reference rates for non-USD fiat currencies come from the
European Central Bank (https://www.ecb.europa.eu/), converted from EUR-based
rates to USD-based rates and published for information only.
