; RSS-Bridge configuration
;
; The .php extension is deliberate, not a mistake: the file is served from a
; web root, and the leading `;` comment syntax means PHP would emit nothing if
; it were ever requested directly. Keep the name as is.
;
; This file is mounted read-only at /config. Nothing in the web interface
; writes here: the RSS-Bridge page browses bridges and generates feed URLs, it
; is not an admin panel.
;
; ANY CHANGE HERE NEEDS A RESTART:
;   docker compose restart rss-bridge

[system]
; Which bridges appear in the interface. The wildcard enables every bridge
; shipped with RSS-Bridge, which is what you want while exploring.
;
; Narrow it once you know what you use: each bridge is community-contributed
; code that fetches remote sites.
;   enabled_bridges[] = MastodonBridge
;   enabled_bridges[] = CssSelectorBridge
enabled_bridges[] = *

[cache]
type = "file"
; Prune cached responses older than this (seconds). 24h keeps the volume small
; while sparing the source sites a fetch on every FreshRSS poll.
timeout = 86400

[authentication]
; Off by default: the stack listens on 127.0.0.1 only (see .env, BIND_ADDR).
; If you open it to the network, turn this on and set a login, or anyone can
; use your server to fetch arbitrary sites.
enable = false
username = "admin"
password = ""

[error]
; Report bridge failures in the feed itself, so a broken bridge surfaces in
; FreshRSS instead of failing silently.
output = "feed"
report_limit = 3
