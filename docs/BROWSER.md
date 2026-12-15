# Browser and social evidence

[Documentation index](INDEX.md)

The managed browser is a separate local service included in the full stack. It supports Chromium and Firefox, named profiles, encrypted profile backup/restore and explicitly selected page captures. Keep its desktop service bound to loopback.

Use the Browser view to select a profile and review capture state. Captures retain provenance such as URL, timestamps, browser version, screenshot and bounded HTML artifacts. Login walls and challenges remain visible as limitations, not successful observations.

Supported collectors (Instaloader, gallery-dl, yt-dlp, Maigret and the built-in TikTok, profile verification and profile enrichment collectors) receive temporary, scoped browser-session exports by default, and reuse bot-check clearance cookies you have earned in the browser. Sign in with investigation (sock-puppet) accounts only. Turn session sharing off (Settings, or `OSINT_BROWSER_SHARE_SESSIONS=false`) to keep those collectors anonymous. See [session and clearance sharing](MANUAL.md#session-and-clearance-sharing). Protect browser profiles and encrypted backups as credential stores. Public Instagram browser observations and Instaloader API results are separate evidence paths; failure of one does not establish the absence of an account.

## Browser extensions

The Chromium Sock Browser bundles six extensions, loaded with `--load-extension` and `--disable-extensions-except` from `/opt/corvus-extensions`. The browser agent drops Playwright's default `--disable-extensions` argument only when at least one extension is loaded. Versions, commits and checksums are in `THIRD_PARTY_NOTICES.md` and `upstreams.lock.json`.

| Extension | Default | Page scripts | Notes |
|---|---|---|---|
| Search by Image | on | all web pages | Reverse image search; contacts the engine you pick, on click only. |
| ArchiveWeb.page | on | none | Web-archive recorder. Uses the `debugger` permission, which attaches only when you start a recording. |
| SingleFile | on | all pages, including a main-world hook | Saves a page as one HTML file. |
| InVID-WeVerify | on | none declared | Video and image verification. Basic tools work without an account; advanced tools need a free account created through the extension's sign-in. Analytics hosts are blocked. |
| Mitaka | on | http and https pages | Searches a selected indicator on threat-intelligence sites, on click only. |
| Buster | **off** | reCAPTCHA frames | Officer-operated challenge helper that uses an external speech service. Corvus never starts it. |

Set each one under **Settings, Browser extensions**. The choice is saved with the other runtime options and pushed to the browser agent, which stores it in the browser profile volume. It takes effect the next time the browser context is launched, for example after restarting the browser service or switching engine or identity. If the browser service was down when you saved, save again once it is running.

Evidence integrity: every capture manifest records the configured extension ids and the loaded extensions with versions; the same ids appear in the capture audit event, and the Managed browser page lists the loaded extensions. All bundled extensions act only when you click them, but Search by Image, SingleFile, Mitaka and Buster place small scripts in every page. To keep those out of automated captures, set `OSINT_BROWSER_EXTENSION_CAPTURE_MODE=true` in `.env`: before the first automated capture it relaunches Chromium without them (this closes any tabs you had open) and brings them back after about three minutes without capture activity (browser-agent `BROWSER_EXTENSION_RESTORE_SECONDS`). It is off by default so captures never close your tabs.

The Firefox engine does not load extensions. Only Manifest V3 extensions are bundled.

## Offline imports

Import an authorised Telegram Desktop JSON export or a DiscordChatExporter JSON / discrawl-compatible SQLite archive through the relevant case controls. These parsers work locally and do not contact Telegram or Discord. Imported message, sender and relationship information retains source provenance; attribution remains an analyst decision.

## Video evidence

The yt-dlp metadata action accepts supported public video URLs and does not download media. A separate explicit TikTok evidence action can retain an individual public video (up to 12 MiB), metadata, hashes and an acquisition manifest. Use its dedicated ZIP for large files that may exceed the ordinary evidence bundle's raw-file limit. Availability depends on upstream response.

See [managed browser](MANUAL.md#8-managed-sock-browser), [imports](MANUAL.md#15-telegram-and-discord-evidence-imports), and [privacy](PRIVACY.md).
