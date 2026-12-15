# Changelog

## Unreleased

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
