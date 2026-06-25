# Steam Price Checker

A small macOS/Linux/Windows desktop app for looking up Steam game prices in **VND** and **UAH**, along with historical lows pulled from CheapShark and IsThereAnyDeal, with a local SQLite-backed tracker that builds your own price history over time.

<details open>
<summary><b>🇬🇧 Introduction (English)</b></summary>

### What it does

- Accepts a **game title** or a **Steam store URL** (`/app/<id>/` or `/sub/<id>/`).
- Fetches the **current Steam price** for **Vietnam (VND)** and **Ukraine (UAH)** directly from Steam's `appdetails` / `packagedetails` API — these are Valve's actual purchasing-power-adjusted prices, not currency conversions.
- Shows two historical lows side by side:
  - **CheapShark** — lowest price ever seen across all stores it tracks (Steam, GMG, Humble, etc.).
  - **IsThereAnyDeal** — lowest *Steam-store-only* price, with native regional currency where available; falls back to a clearly-labeled FX-converted figure when ITAD has no per-region data.
- Disambiguates ambiguous title searches by showing a **clickable list of matches** instead of silently fuzzy-matching.
- Shows every **purchasable edition** (Standard / Deluxe / Ultimate / etc.) for an app and lets you click through to price each one.
- One-click **Open in SteamDB** for the authoritative Steam-region chart that we can't legally scrape.
- Runs a **local price tracker**: every search records the current price into a local SQLite, and a background thread re-polls your watchlist every 6 hours. Over time the local "lowest you've personally observed" becomes a real, region-accurate history you control.

### Why
SteamDB is the ground truth for per-region Steam history, but they don't expose an API and block scrapers behind Cloudflare. The next-best mix — Steam's own live API for current prices, ITAD for Steam-native historical lows where available, CheapShark for cross-store context, plus a local tracker so you accumulate your own SteamDB-lite — produces results that match SteamDB for most apps and stays legal/sustainable.

</details>

<details>
<summary><b>🇻🇳 Giới thiệu (Tiếng Việt)</b></summary>

### Chức năng

- Nhận **tên game** hoặc **URL Steam** (`/app/<id>/` hoặc `/sub/<id>/`).
- Lấy **giá hiện tại trên Steam** cho **Việt Nam (VND)** và **Ukraine (UAH)** trực tiếp từ API `appdetails` / `packagedetails` của Steam — đây là giá khu vực do Valve quy định, không phải quy đổi tỷ giá.
- Hiển thị hai mức giá thấp nhất lịch sử cạnh nhau:
  - **CheapShark** — giá thấp nhất từng ghi nhận trên mọi cửa hàng (Steam, GMG, Humble…).
  - **IsThereAnyDeal** — giá thấp nhất *chỉ trên Steam*, ưu tiên giá nội tệ; nếu ITAD không có dữ liệu khu vực, app sẽ quy đổi từ USD và ghi rõ là *xấp xỉ*.
- Khi tên game mơ hồ (ví dụ "Dragon ball"), app hiển thị **danh sách kết quả khớp** để bạn tự chọn, thay vì đoán mò.
- Hiển thị tất cả **phiên bản** của một game (Standard / Deluxe / Ultimate…) và cho phép click vào từng bản để xem giá.
- Nút **Open in SteamDB** mở trang SteamDB tương ứng — đây vẫn là nguồn chính xác nhất cho lịch sử giá theo khu vực mà không có API hợp pháp nào thay thế được.
- Có **bộ ghi giá nội bộ**: mỗi lần tìm kiếm sẽ lưu giá hiện tại vào SQLite, và một luồng nền tự động quét lại watchlist mỗi 6 giờ. Sau một thời gian, "giá thấp nhất bạn đã quan sát" sẽ trở thành lịch sử giá thật của riêng bạn.

### Lý do
SteamDB là nguồn chuẩn cho lịch sử giá Steam theo khu vực, nhưng họ không có API công khai và chặn scraping bằng Cloudflare. Cách tốt nhất tiếp theo là kết hợp: API Steam cho giá hiện tại, ITAD cho giá thấp nhất theo khu vực, CheapShark cho ngữ cảnh đa cửa hàng, cộng với bộ ghi nội bộ để bạn tự xây "SteamDB-lite" cho riêng mình — vừa hợp lệ, vừa duy trì được lâu dài, và khớp dữ liệu với SteamDB ở phần lớn các trường hợp.

</details>

---

## Setup

### Requirements
- **Python 3.10+** with a **Tk 8.6+** build (required by `customtkinter`).
  - macOS: the Xcode-bundled Python 3.9 ships Tk 8.5 and will render an empty window. Install via [Homebrew](https://brew.sh) — `brew install python@3.12 python-tk@3.12` — or use the [python.org installer](https://www.python.org/downloads/macos/).
  - Verify with: `python3 -c "import tkinter; print(tkinter.TkVersion)"` — must print **8.6**.

### Install
```bash
git clone git@github.com:zephiel1802/SteamPriceChecker.git
cd SteamPriceChecker

# Use Homebrew's Python 3.12 (Apple Silicon path; adjust for Intel/python.org)
/opt/homebrew/bin/python3.12 -m venv .venv
source .venv/bin/activate

pip install --upgrade pip
pip install customtkinter requests
```

### Configure the IsThereAnyDeal API key (optional but recommended)
1. Register a free app at https://isthereanydeal.com/apps/my/ to get an API key.
2. Drop the key into a local `.itad_key` file in the project root (one line, no quotes), **or** export `ITAD_API_KEY` in your shell.
3. `.itad_key` is git-ignored — it never leaves your machine.

Without a key the app still works; the ITAD historical-low section will show a "set the key" hint instead of data.

### Run
```bash
python steam_price_checker.py
```

### Build a standalone macOS .app (optional)
The project doesn't ship a packaged build script yet. Common path is [`pyinstaller`](https://pyinstaller.org/):
```bash
pip install pyinstaller
pyinstaller --windowed --name "Steam Price Checker" steam_price_checker.py
```
The bundle lands in `dist/Steam Price Checker.app`. It needs Tk 8.6 in the embedding Python (same caveat as above).

---

## Data sources

| Source | Used for | Cost | Notes |
|---|---|---|---|
| Steam `appdetails` / `packagedetails` | Live VND + UAH prices, edition list | Free, no key | Native regional prices. Free games / region-locked titles return `null`. |
| [CheapShark](https://apidocs.cheapshark.com/) | Cross-store historical low (USD) | Free, no key | Aggregates Steam + GMG + Humble + others. USD only. |
| [IsThereAnyDeal](https://docs.isthereanydeal.com/) | Steam-only historical low (native currency where available) | Free, key required | Per-region history coverage varies; falls back to FX-converted USD when missing. |
| [open.er-api.com](https://open.er-api.com) | USD → VND/UAH FX rate | Free, no key | Only used as a labeled fallback when ITAD has no native regional data. |
| Local SQLite (`price_history.db`) | Your own tracked lows | — | Polled every 6h while the app is open. Append-on-change, never duplicates rows. |
| [SteamDB](https://steamdb.info) | Authoritative regional chart | — | Linked via the **Open in SteamDB** button. Never scraped — SteamDB's ToS forbids it. |

---

## Technical debt

- **Single 800+ line file.** Everything — networking, SQLite, UI, threading — sits in `steam_price_checker.py`. Splitting into `clients/`, `store.py`, `ui/` would help testing and reuse.
- **No tests.** No unit tests for the API clients, no integration tests for the resolver. Network-touching code is the riskiest part and the most untested.
- **Errors are caught broadly.** `_do_search` traps `Exception` as a last-resort guard; specific failure modes (e.g. ITAD throttle, Steam empty response) are bucketed into a generic message.
- **No retry/backoff.** Transient 5xx responses from upstream APIs fail immediately.
- **Polling thread isn't process-survivable.** If the app crashes or is closed, no polling happens. The tracker is a "while-running" log, not a daemon. A `--poll-only` CLI mode plus `launchd`/cron would fix this.
- **ITAD title-based lookup for packages is fuzzy.** When we don't have an appID (sub URL flow), we match by Steam package name. ITAD often resolves that to an unrelated game's USD low.
- **`option_text` parsing is regex-based.** Strips HTML tags and the `" - $XX.YY"` price suffix with a couple of regexes. Locale-specific formats (e.g. `"€"` instead of `$`, or non-Latin scripts) will leak the price into the edition name.
- **FX conversion is "today's rate".** The CheapShark and (fallback-mode) ITAD USD → VND/UAH approximations use the current FX rate, not the rate on the date the low was set. Fine as a hint, wrong as an audit trail.
- **No watchlist management UI.** Every search auto-adds to the watchlist; there's no way to remove entries except by editing the SQLite directly. The watchlist will grow indefinitely.
- **CTk Tcl/Tk version footgun.** Mentioned above, but worth flagging — silent failure mode (empty window) is hostile.

---

## TODO

### Soon
- [ ] **Headless `--poll-only` mode** + a sample `launchd` plist for the local tracker to run on schedule even when the GUI is closed.
- [ ] **Watchlist management view** — list tracked games, remove entries, show last-poll timestamp per game.
- [ ] **Export local history to CSV** — easy hand-off to spreadsheet tools.
- [ ] **Retry + backoff** on transient HTTP errors (timeouts, 5xx) with a small exponential schedule.
- [ ] **Cache `fetch_fx_rates()` in-memory** for the lifetime of the process — it's called multiple times per search.

### Eventually
- [ ] **Split the codebase into modules** (`clients/`, `store.py`, `ui.py`, `resolver.py`) and add pytest fixtures with recorded HTTP responses.
- [ ] **Better candidate UI** — show thumbnail / release year / platforms so duplicates are easier to tell apart.
- [ ] **Currency picker** — let the user choose any pair of regions, not just VN+UA.
- [ ] **Bundle URL support** (`/bundle/<id>/`) — currently rejected because Steam doesn't expose a public price API for bundles. May need to scrape the meta tag from the bundle page.
- [ ] **Alerts** — notify when a tracked game drops below a threshold price.
- [ ] **Localise the UI** (currently EN only).
- [ ] **Package as a real macOS app** with a code-signed bundle and embedded Tk 8.6 so end-users don't need to set up Python themselves.

### Won't do
- [ ] **Scraping SteamDB.** Their ToS forbids it; their Cloudflare setup makes it fragile; and there's no clean way to do it without violating either. The "Open in SteamDB" button is the supported escape hatch.

---

## License

[MIT](LICENSE)
