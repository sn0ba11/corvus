# Changelog

## Unreleased

- The Corvus shortcut repairs tool containers that cannot be reached by name. This happened when a second Corvus folder started containers under the same name, and made every tool fail with "Name or service not known" while all containers showed as running. The shortcut recreates them from the installed copy and names the other folder.
- New "Marketplace Profiles" username collector, selected by default, checks Vinted, eBay and Adverts.ie. Vinted counts only an exact username match. eBay is bot-protected, so a blocked or unrecognised page is reported as inconclusive with the link to open in the Sock Browser, and only eBay's own "user not found" page counts as a miss. Adverts.ie profiles have no usernames, so Corvus asks the local SearXNG for indexed member pages and compares the profile name; it never reports Adverts.ie as not found.
- Blackbird is now installed by default. It was left out of installs while searches still selected it, so it always failed. The installer builds it on your machine from the official repository; Corvus does not ship Blackbird itself because it has no published licence.
- The Windows Corvus shortcut now starts Corvus properly: it opens Docker Desktop if needed, starts any stopped Corvus services without rebuilding, checks they are running and opens the browser only once Corvus answers. A problem is explained in a message instead of a dead page.
- New "Stop Corvus" shortcut stops Corvus and closes Docker Desktop (when nothing else is using it) to free its memory. Investigations and settings are kept. `start` and `stop` commands are also available in `OSINTWorkbench.ps1` and `scripts/installer.py`.
- The Sock Browser now ships with six optional browser extensions for Chromium: Search by Image, ArchiveWeb.page, SingleFile, InVID-WeVerify and Mitaka (on by default) and Buster (off by default). Each can be switched on or off in Settings under Browser extensions; a change takes effect the next time the browser launches. Every capture records which extensions were loaded. Setting `OSINT_BROWSER_EXTENSION_CAPTURE_MODE=true` pauses the extensions that place scripts in web pages during automated captures; it is off by default because the pause relaunches the browser and closes open tabs. The Firefox engine does not load extensions.
- The "What's new" panel on the dashboard and update page now lists the release notes for the installed version. It previously showed only a collapsed technical commit record, so it looked empty after an update.
- Session sharing now works out of the box. `OSINT_BROWSER_SHARE_SESSIONS` defaulted to `false` in the application, `docker-compose.yml` and `.env.example`, so the Settings toggle read "enabled" while no session was ever shared. It now defaults to `true` everywhere; installers leave an explicit choice in `.env` alone. If a deployment sets it to `false`, the Settings page says sharing is disabled by the deployment. Signed-in account cookies are never sent through a proxy or Tor, since a login appearing from a new exit address can get a sock-puppet account locked.
- Logged-in session detection also recognises Google (`SID` or `__Secure-1PSID`), X/Twitter (`auth_token`), LinkedIn (`li_at`) and Reddit (`reddit_session` or `token_v2`). Maigret counts as signed in when any platform in its scope is.
- yt-dlp (explicit video-metadata and TikTok evidence actions) receives a scoped session jar (YouTube, Google, Instagram, Facebook, TikTok, X/Twitter, Reddit) and the browser User-Agent. The tool runner re-validates cookie names, values and domains against yt-dlp's scope.
- Built-in collectors (TikTok public profile, profile verification, profile enrichment) can use the signed-in session for their own platforms. Cookies are attached in the egress layer only when the request host is inside both the cookie's domain and the collector's declared scope, never to subject-controlled hosts, with the browser's User-Agent. Findings record `session_mode`.
- Clearance sharing: bot-protection cookies (`cf_clearance`, `datadome`, `_abck`, `incap_ses_*` and others) earned in the Sock Browser are kept in a bounded in-memory store (cookie expiry, at most 2 hours) and reused by built-in collectors for matching hosts and by Maigret, gallery-dl and yt-dlp within their own scope. Never used through a proxy. The Chrome impersonation profile is chosen to match the browser's version. Findings record `clearance_used` and `clearance_hosts`. New browser-agent endpoint `/v1/clearance/export`.
- Adds the optional dnstwist Lookalike Domains collector. It finds registered lookalike domains (typosquats, homoglyphs, TLD swaps) of a queried domain and reports them as leads, at most 300 per run. Its DNS queries are made directly from its container and do not use the proxy setting.
- Adds the optional Mailcat Email Candidates collector. It reports possible email addresses for a username from 23 providers' signup, recovery and SMTP checks. Reported addresses are leads, and provider errors are inconclusive rather than negative. Providers that need a headless browser are excluded.
- Website and profile collectors (public username profiles for DEV Community, TikTok, Telegram, Snapchat, Live Site Intelligence, phone presence, Bing name search, profile verification and enrichment, avatar caching and location-evidence collection) fetch with a Chrome TLS/HTTP fingerprint through `curl_cffi` when `OSINT_BROWSER_IMPERSONATION` is on (default). DNS is still resolved, validated and pinned by Corvus. Findings record `fetch_profile` (`chrome-impersonation` or `corvus-default`). Documented APIs keep the Corvus client identity.
- Requests are paced per site (`OSINT_HOST_MIN_INTERVAL_SECONDS`, default 1.5s, plus up to `OSINT_HOST_INTERVAL_JITTER_SECONDS`, default 1s). A 429/503 `Retry-After` of up to `OSINT_RETRY_AFTER_MAX_SECONDS` (default 30s) is waited out and retried once for GET/HEAD/OPTIONS; longer waits are still reported as rate limited.
- DEV Community is queried again in the public username profile collector.
- Added `scripts/blocking_probe.py`, a manual diagnostic comparing plain and impersonated requests against the endpoints Corvus uses.
- Adapter guidance now permits anti-blocking techniques provided the technique is recorded and rate limits are still reported.

## 0.2.0-rc14

- The Windows installer upgrades installations made from Corvus builds that predate the public release. It previously stopped with a rejected (non-fast-forward) Git fetch. The installer moves the application checkout to the release and keeps the earlier version in a `corvus-pre-migration-*` Git branch. Local configuration and Docker volumes are unchanged.

## 0.2.0-rc13

- The Windows installer, its shortcuts and the uninstaller carry the Corvus raven icon at every standard size from 16 to 256 pixels. Windows and Linux builds embed identical artwork.
- The installation and uninstallation wizards show Corvus artwork in place of the stock NSIS images.
- The installer metadata names Corvus as product and publisher and records the release version.

## 0.2.0-rc12

- Initial public release candidate of Corvus.
- Includes local investigations, evidence review and export, and optional external collectors.
