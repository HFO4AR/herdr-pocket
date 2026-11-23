# Antigravity CLI (`agy`) adaptation (2026-11-23)

- Added first-class Antigravity CLI (`agy`) support across bridge, WebView UI, and Android watcher:
  - Read-only transcript catalog & paging for `~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript.jsonl` with read-only metadata from `conversation_summaries.db` (title, `file://` workspace URI decoding, parent/child sub-agents, run status; falls back to `<USER_REQUEST>` when DB is absent). Private `thinking`, `SYSTEM_MESSAGE`, and `CHECKPOINT` rows are omitted; compact JSONL tool args are unwrapped and linked to `GENERIC` results by `step_index`; `USER_INPUT` media images are served only from owned non-symlinked files under `~/.gemini/antigravity-cli`.
  - Live history resolution via `native-process` open FD link (`~/.gemini/antigravity-cli/presence/<uuid>.lock`) and `--conversation` argv flags (Herdr, tmux, and standalone native sessions).
  - TUI input box (`>` between rules) replace/verify path, mode bar parsing (`default` / `accept-edits` / `auto` / `plan` / `bypass`) + `Shift+Tab` cycling, braille spinner activity parsing, `ask_question` (`Other` text row) and picker menu parsing, slash commands + `.agents/skills` / `~/.gemini/config/skills` discovery, graceful `/exit`, `create` (`--kind agy`), `resume` (`--conversation <uuid>`), and secret-file refusal for `~/.gemini/antigravity-cli/settings.json` / `jetski_state.pbtxt` / `~/.gemini/*oauth*`.
  - WebView UI: first-class `Ag` avatar, `Antigravity` history filter, `edit_file` / `write_file` diff & `read_file` / `run_command` timeline rendering, `ask_question` support, mode bar, slash popup, create/resume/close sheets, and generic `<dir>: agy --...` title filtering (also in `WatchService.kt`).
- PASS: `python3 -m unittest discover -s tests` — 587 tests, OK (including 9 new tests in `tests/test_agy.py`).
- PASS: `node scripts/test_markdown.cjs` and `CHROME_BIN=/usr/bin/google-chrome npm test` — full offline Playwright UI suite including new `scripts/test_agy_ui.cjs`.
- PASS: `./gradlew testDebugUnitTest assembleDebug assembleDebugAndroidTest lintDebug` (Temurin JDK 21) — build, unit tests, and lint, 0 errors.
- READ-ONLY LIVE CHECK: ran bridge `catalog`, `history`, `agents`, `read`, and `glance` read-only against local Herdr and 6 live `agy` panes; all 6 resolved via `native-process` presence lock, mode bar parsed `auto`, and glance returned turn summaries. No live agent received input or keys.
- NOT VERIFIED: real handset or Android emulator run (covered by GitHub Actions CI emulator job).

# ch images per account, full-access approval, and visible session modes (2026-11-22)

- Pictures sent to a ch session arrived as a `ch-file://` address, but the remote agent's `ch-local fetch` answered `attachment unavailable`. ch caches attachments per account: the bridge ran plain `ch share-image`, which selected the default account (whose state root is `~/.local/share/ch`), while a secondary account's fetch bridge reads `~/.local/share/ch/accounts/<hash>`. The bridge now resolves the routed pane's account (the host in the relay's own `["ch","--host",<host>,"resume",…]` argv item, else the unique `ch hosts` target equal to the live SSH attach destination) and runs `ch --host <account> share-image`; when neither identifies one the prompt is refused with `没发出去：认不出这个 ch 会话属于哪个账户…` and no receipt. Storing the picture in the controller's `~/share` would not help: the agent's Read runs on the remote computer and reaches the controller only through ch's attachment/fetch channel.
- Full access could not be approved from the phone because `ch_standing()` dropped the `full` / `workspace` fields, so the phone sent a plain `decide`, which ch refuses for any standing ask. Those fields are now kept and the phone sends `decide_standing`; the UI names the mode (「完全访问」/「工作区 git 可写」), warns that it removes the sandbox with no time limit (sudo, network, any path), and labels its confirmation button accordingly.
- ch's `__control-serve list` omits session modes and its `standing_remove` only knows ordinary rules. The bridge now reads `<control>/standing.json` read-only and adds `standing.modes` to `chConsole list` (and `modes` to `chApprovals`). The 「端口与 SSH」 page lists them with the note that only the computer's `ch control` can close them; the phone never offers a remove action for them.
- PASS: `python3 -m unittest discover -s tests` — 578 tests, OK. New: image account via the relay host, host-list fallback, unknown-account refusal (no `ch share-image` call, no receipt); `ch_standing` keeps `full`/`workspace`; `ch_modes` validation/expiry; `list` merging modes.
- PASS: `CHROME_BIN=/usr/bin/google-chrome npm test` — full browser suite, exit 0 (offline fakes). `test_chconsole_ui.cjs` covers the full-access warning/confirmation and sends `decide_standing`, the modes section on the ports page, and modes in the old-ch read-only view; re-run alone after the last UI edit, PASS.
- PASS: `./gradlew assembleDebug lintDebug` (Temurin JDK 21) — build and lint, 0 errors.
- READ-ONLY LIVE CHECK: imported the bridge and walked `user_processes()`; all five running ch relays resolved to their configured accounts. `ch hosts` output was read only; no session was sent an image and no approval was made.
- NOT VERIFIED: a real handset or emulator; a live image fetch by a remote agent after the `--host` change; approving full access on a live ch; and closing a mode from the phone (deliberately not offered). These need a real ch session and a person's approval.

# Codex queued follow-up inputs: the Shift+← answer key, and why a file message stopped (2026-11-18)

- Two reports from the phone. (1) A Codex question could not be answered: the screen says `shift+← to answer`, but the app's confirm panel only offered ↑ ↓ Enter Esc Ctrl+C, and the bridge's agent-key allowlist rejected `shift+left` even though Herdr and tmux both map it (`shift+left` / `S-Left`). The allowlist now carries `shift+left`; the confirm panel reads the visible screen's own hint (`confirmHintKeys`, last 15 lines) and offers that key as the primary button, with Enter demoted. PROTOCOL.md records the key and the tmux mapping.
- (2) A queued message with a PDF never reached Codex and the queue paused with `粘贴以后输入框里一直没出现这条`. Cause: while Codex holds a question behind its own queue (`• Queued follow-up inputs`, or `Messages to be submitted at end of turn`), its composer stays on screen with the placeholder, but typed text joins Codex's queue and the box stays empty, so `box_send` could never verify the paste and refused with `missing`. The screen is now a dialog: `codex_queued_inputs` (exact header/hint lines above the composer) makes the Herdr status report `blocked` with `screen: "queued"` (Herdr's own status kept as `herdr_status`), and the tmux screen state report `blocked`; a prompt or exit command is refused before the receipt and before any paste (`没发出去：它把一个提问放在一边了…先按 Shift+← 回答那个问题，再点继续`), so the queue pauses with that reason instead of retrying a paste into the queue. The screen's hint is also repainted onto a confirm panel that was drawn before the read arrived (`confirmHintRepaint`).
- PASS: `python3 -m unittest discover -s tests` — 573 tests, OK. New tests: `test_herdr_draft.test_codex_queued_followup_inputs_refuse_the_prompt` (coloured and blind screens, the end-of-turn label, no false positive from a distant conversation line), `test_answer.test_codex_queued_inputs_read_as_waiting_and_hold_the_prompt` (status `blocked`/`screen:"queued"`, refusal, then Herdr's `done` stands again once the header is gone), `test_tmux_agent.test_queued_followup_inputs_block_the_prompt`, `test_generic.test_shift_left_opens_codex_queued_inputs`, and the tmux `S-Left` mapping test.
- PASS: `CHROME_BIN=/usr/bin/google-chrome node scripts/test_answer_ui.cjs` — including `a question Herdr calls done is shown as a card…` and the queued-follow-up scenario, now made deterministic for the repaint: the panel is drawn with no screen text, then the read arrives and the `Shift+←` primary button appears, sends `key shift+left` and toasts `已发送 Shift+←`; `Enter 确认` is not primary there.
- PASS: browser suites `test_queue_ui.cjs`, `test_chat_ui.cjs`, `test_help_ui.cjs`, `test_keys_ui.cjs`, `test_generic_ui.cjs`, `test_tmuxagent_ui.cjs`, `test_status_ui.cjs`, `test_follow_ui.cjs`, `test_files_ui.cjs` — all offline fakes, no page errors.
- NOT RUN: `./gradlew assembleDebug lintDebug` — this host has only Java 25 (the same environment limit as the 2026-11-08 and 2026-11-06 sections); no Kotlin changed for this fix (assets only).
- NOT VERIFIED: a real handset, emulator, Herdr/Codex session, and the exact live redraw order of Codex's queue header on a 46-column pane. The queued-inputs screen shape and hint come from the person's screenshots (sanitized fixtures); no live agent was sent anything (AGENTS.md).

# chat cache retention (2026-11-08)

- Older history conversations reopened with no cached copy and waited on the computer. Three causes: the page capped a chat by JavaScript characters (500k) while `LocalCache` caps UTF-8 bytes (1.5 MB), so a Chinese-heavy or long tail was refused by the native store (`put` → `false`, ignored); entries filled up to ~1.5 MB each, so the 32 MB total held only a few dozen chats; and a chat's first write sat behind the 1.2 s debounce, so glancing at an old conversation and leaving could persist nothing.
- The page now measures the serialized payload and keeps the newest rows within 400 KB of UTF-8 bytes (sub-agent chips counted and capped at 60), far below `MAX_ENTRY`; the first write after opening a chat goes out at once, later updates stay debounced; `cacheFlush` writes pending entries on `pagehide` / the page becoming hidden. `LocalCache.MAX_TOTAL` is now 64 MB. Help text and SECURITY.md were updated to match.
- PASS: `CHROME_BIN=/usr/bin/google-chrome node scripts/test_cache_ui.cjs` — cached list/chat while connecting, refresh in place, the new byte-trim case (80 Chinese rows of ~20k characters trimmed under 400 KB, newest row kept, children capped), flush of a pending write, demo never cached, clear works.
- PASS: `CHROME_BIN=/usr/bin/google-chrome npm test` — the full browser suite, exit 0. The related suites (`test_settings_ui.cjs`, `test_help_ui.cjs`, `test_lists_ui.cjs`, `test_chat_ui.cjs`, `test_resume_ui.cjs`, `test_resume2_ui.cjs`) also passed individually; `test_cache_ui.cjs` was re-run after the flush assertion was added.
- NOT RUN: `./gradlew :app:compileDebugKotlin` — this host has only Java 25 and the bundled Kotlin's `JavaVersion` parser rejects `25.0.4.1` (the same environment limit recorded in the 2026-11-06 section); no JDK 17 is installed. The Kotlin change is one constant (`MAX_TOTAL`).
- NOT VERIFIED: a real phone, that earlier conversations now show their cached copy before the SSH read, and the encrypted store's eviction over 64 MB. No emulator or handset was attached; retention was checked by reading `LocalCache` and with the offline UI fixture.

# ch approval console (2026-11-06)

- Added the phone side of ch-cli's `ch control`: `chSummary` / `chApprovals` (read-only queue) and `chConsole` (forwarded to the resident `ch __control-serve`), a full-screen console in `chconsole.js` (approvals, ports / SSH / persistent rules, bridge pause / close / reopen), the 会话 banner / toolbar entry / nav count and a background notification. No automatic approval and no replay of an unknown mutation.
- Added `src/control_ops.rs`, `src/control_server.rs` and `tests/control_server.rs` in ch-cli: a 0600 same-UID Unix socket, single-instance lock, atomic decide / decide_and_open / decide_standing, `ports::Holder` lifetime, shutdown that closes only temporary ports. New files plus two `lib.rs` lines and one hidden subcommand in `main.rs`; the existing TUI was not modified.
- PASS: ch-cli `cargo test --test control_server` — 23/23 (list + decided filtering + guardian off, first-decision-wins, truncated text refusal, list truncation, decide_and_open rollback + no extension of an existing port, decide_standing rollback + folder, ports open/close/extend/close-session/close-all, holder conflict, bridge flags + closed/paused/open gates, pause/resume, socket 0600, double instance, stale socket, symlinked account state, shutdown, idle-with-ports, probe, bad version/op).
- PASS: ch-cli `cargo clippy --all-targets -- -D warnings` (the earlier `standing.rs:1025` warning was fixed by the agent working on that file).
- PASS: full ch-cli suite with `TMPDIR=/var/tmp/ch-test-tmp` (the `context_rules` test fails only when a stray `/tmp/.git` or `/home/yuki/.git` is an ancestor of its temporary directory; two real-process/tmux tests failed only when the whole suite ran in parallel and passed individually).
- PASS: herdr-pocket `python3 -m unittest discover -s tests` — 566 tests, including the new `tests/test_ch_console.py` (10 tests).
- PASS: browser suites `test_chconsole_ui.cjs` (new), `test_lists_ui.cjs`, `test_guard_ui.cjs`, `test_settings_ui.cjs`, `test_answer_ui.cjs`, `test_sftp_ui.cjs`, `test_new_ui.cjs` — offline fakes, 320 px, dark and tablet checks. The active guardian banner is covered by the UI fake; the Rust test covers `guardian.active: false` (constructing a live guardian window needs Landlock and a full scan, so that path is checked on the UI side).
- NOT RUN: `./gradlew assembleDebug lintDebug` — this host has only Java 25 and Gradle 8.13 refuses it; no JDK 17 is installed. The Kotlin changes (allowlist + WatchService notification) are unbuilt here.
- NOT VERIFIED: a real handset, a real ch with `__control-serve`, opening ports through real `pasta`, and the phone's notification tap. All tests used synthetic state and fake sockets.

# preview-87 integration: Office + CC Switch (2026-10-20)

Integration branch `agent/preview87-integration-10201516` on `805cae1` (Phase 1 images/PDF + Phase 2 media). Merged `agent/preview3-10201303` (`97782db`) first, then `agent/ccswitch-10201303` (`71c2fc8`).

- Office images now share Phase 1's derived registry: `Previews.putDerived` writes `AssetKind.OFFICE` files under `cacheDir/sftp-preview-derived/office/`, and `PreviewServer`'s `/preview/office/<40-hex>` route authorizes them through the same `derived` map (`assetFor(..., AssetKind.OFFICE)`); unregistered or active content still gets 404. `PreviewFiles` resolves preview sources, media and Office derived keys read-only.
- PASS: `python3 -m unittest discover -s tests` — 546 tests, OK (535 bridge + 11 CC Switch).
- PASS: `./gradlew testDebugUnitTest --offline` — 12 Office JVM parser tests.
- PASS: browser suites `test_sftp_ui.cjs`, `test_sftp_media_ui.cjs`, `test_sftp_motion_ui.cjs`, `test_sftp_office_ui.cjs` and `test_ccswitch_ui.cjs`. One `test_sftp_ui.cjs` run failed only on the stale post-多选 selection-bar count and passed on retry; the other four passed first time.
- PASS: `./gradlew assembleDebug assembleDebugAndroidTest lintDebug --offline` — debug APK, instrumentation APK, 0 lint errors (15 pre-existing warnings).
- Test harness: the combined Phase 1–4 page crossed Chrome's data-URL canonical limit; `scripts/ui_bundle.cjs` now drops column-0 `//` comment lines (behaviour-neutral) before building the `page.goto` data URL, keeping the bundled test page under 2 MiB.
- NOT VERIFIED: emulator/instrumentation and `scripts/smoke_ui.py` (not run), real WebView interception, real Office documents on a handset, and a phone-triggered CC Switch against a live config. The Phase notes below remain the per-phase evidence.

# Preview Phase 1: images and PDF clarity (2026-10-20)

Worktree `agent/preview1-10201236` on base `8146f19`. This phase adds the local preview asset channel and replaces inline `data:` image/PDF previews with cache-file URLs. No media or Office preview was added.

- PASS: `python3 -m unittest discover -s tests` — 535 bridge tests, OK (bridge code unchanged).
- PASS: `CHROME_BIN=/opt/google/chrome/chrome node scripts/test_sftp_ui.cjs` — browser fixture serves a generated 2400×3200 PNG at `https://pocket.invalid/preview/<key>` and `/preview/page/<token>`. Asserted the original image URL loads with `naturalWidth=2400`, no preview image/PDF page uses `data:`, pinch/rotate/fit/1:1 work, PDF page requests are device-pixel-width (>1600, ≤4096), numeric page input/slider navigation and rotation reset work, 320 px layout fits, and `securitypolicyviolation` stayed empty.
- PASS: `CHROME_BIN=/opt/google/chrome/chrome node scripts/test_sftp_motion_ui.cjs` — folder/selection/transfer/reduced-motion checks still pass with the URL-based preview fakes and no CSP violations.
- PASS: `JAVA_HOME=/tmp/herdr-pocket-jdk17 ANDROID_HOME=/home/yuki/Android/Sdk ./gradlew assembleDebug assembleDebugAndroidTest lintDebug --offline -q` — debug APK, instrumentation APK and offline lint.
- Added `PreviewTests.kt` (called by `SecureProfilesTest`; smoke markers `preview-server: PASS`, `preview-pdf: PASS`, plus `preview-webview`): source/derived token authorization, exact bytes, `HEAD`, 200/206/416 ranges, 403/404/405, MIME rejection, and a real `PdfDocument` page rendered through `PdfRenderer` to a high-width JPEG page URL. A probe launches the actual `MainActivity`, registers a PNG, creates an `Image` on the app page and checks `naturalWidth > 0` plus zero CSP violations under `blockNetworkLoads=true`.
- NOT RUN: Android instrumentation, the in-app WebView probe, and `scripts/smoke_ui.py`. This host's emulator (36.4.9) crashed with exit 139 during startup for both API 32 and API 36 AVDs, with hardware and software acceleration. The instrumentation APK compiles, but the device-only PreviewServer/PDF/WebView markers above have not been executed yet.
- NOT VERIFIED: the `blockNetworkLoads=true` + `shouldInterceptRequest` interception gate on a real WebView, native image/PDF memory behavior on a low-RAM phone, and visual sharpness on a physical display. These require the emulator/device run described above; the browser checks use a routed PNG fixture and are not evidence for WebView networking or native bitmap limits.

# 文件 preview phase 2: video/audio (2026-10-20)

Validated source: `89eb603`.

- Added whole-file video/audio caching over the device's existing SFTP session into a separate `cacheDir/media-preview` cache (1 GB LRU quota, 20 MB confirmation, 1 GB hard limit, free-space check) with real byte progress and cancellation. Metadata and a ≤ 512 px JPEG poster come from `MediaMetadataRetriever`; a JSON sidecar plus the original file extension keep name/MIME across process death.
- Added the native `PlayerActivity` (`TextureView` + `MediaPlayer`): play/pause, seek bar, elapsed/total, mute, screen-on, audio focus, headphone-unplug pause, pause on `onPause`, release/pin-end on `onDestroy`, rotation/fullscreen/immersive, and a friendly fallback with 用其他应用打开/分享 for unsupported codecs. The file is pinned while the player is open, so prune and 清除缓存 cannot delete it. The WebView never creates a `<video>`/`<audio>` element and never receives a media URL.
- PASS: 535 Python bridge tests (`python3 -m unittest discover -s tests`).
- PASS: new browser suite `CHROME_BIN=/opt/google/chrome/chrome node scripts/test_sftp_media_ui.cjs`: media rows, real progress, poster/title/artist/duration/size, large-file confirmation, cache hit, native `sftpMediaPlay` call, playback-error inline fallback, `sftpMediaExternal` open/share, cancel on leaving, 320 px layout, and zero `<video>`/`<audio>`/`<source>` elements. Three initial assertions were fixed during the run (the media kind label lives in the sheet, the header subtitle now refreshes after the cache completes, and the tools row is a deliberate horizontal scroller); the suite then passed. The existing `test_sftp_ui.cjs` regression suite also passed.
- PASS: `JAVA_HOME=/tmp/herdr-pocket-jdk17 ANDROID_HOME=/home/yuki/Android/Sdk ./gradlew assembleDebug assembleDebugAndroidTest lintDebug --offline` (debug APK, instrumentation APK and lint; only pre-existing warnings plus player string-literal/translation warnings).
- PASS: browser screenshots from the media suite inspected in light, dark and 320 px layouts (poster, play control, metadata and fallback actions, no clipped card).
- Instrumentation added (compiled, not executed in this worktree): a generated 1 s 8 kHz PCM WAV checks `MediaMetadataRetriever` duration/MIME; a red bitmap checks the JPEG poster; sidecar/extension fallback, pin/clear and LRU eviction use temporary cache files. The SFTP fixture also caches a WAV and checks byte progress, metadata and key length.
- NOT VERIFIED: actual audio/video output, audio focus and headphone unplug on a device. The CI emulator runs `-noaudio` and codec support varies; MediaPlayer playback, fullscreen/rotation and the player's codec fallback remain a manual device check. Instrumentation was compiled only (no emulator run) to avoid interfering with parallel agents.
# Office reading view preview (2026-10-20)

- Added a pure-Kotlin `.docx/.xlsx/.pptx` reader (`office/`) and native session/chunk API (`sftpOfficeOpen/Chunk/Sheet/Slide/Close/Cancel`, at most four sessions). Word: paragraphs/runs, headings/alignment/lists, tables with gridSpan/vMerge, inline images, hyperlink text. Excel: multiple sheets, shared strings, styles, cached formula results, merged cells, column widths/row heights, row windows. PowerPoint: slide order/size, backgrounds, absolute text boxes/pictures, chart/SmartArt/embedded placeholders.
- **PASS: 12 JVM parser tests** (`./gradlew testDebugUnitTest`): DOCX runs/table spans/vMerge/image/link/tracked-change and equation skipping; XLSX sheets/shared strings/styles/date format/cached value/merges/widths; PPTX order/size/background/text/image/chart; ZIP path traversal, compression-ratio bomb, entry-count and encrypted-entry refusals; DOCTYPE/ENTITY (XXE) and XML-depth refusals; OLE/RTF/ZIP probing; relationship path/scheme refusals; missing document part.
- **PASS: 535 Python bridge tests** (`python3 -m unittest discover -s tests`).
- **PASS: Office browser suite** (`CHROME_BIN=/opt/google/chrome/chrome node scripts/test_sftp_office_ui.cjs`): Word continuous blocks with sentinel chunk loading, table colspan, copied styles, asset image, inert `<script>`/event-attribute text, zoom; Excel sheet tabs, sticky headers, cell styles/fill, merged cell, virtual rows with a second row bucket, cell copy, zoom, 320 px; PowerPoint canvas, background/text/image/chart placeholder, next/previous/arrow navigation, counter, zoom; legacy `.doc` and encrypted `.docx` fallbacks; images use `https://pocket.invalid/preview/office/<40-hex>` (no `data:`), CSP allows only the preview origin, no page/CSP errors. The existing `scripts/test_sftp_ui.cjs` suite still passes.
- **PASS: `./gradlew assembleDebug assembleDebugAndroidTest lintDebug --offline`** (JDK 17, Android SDK 35).
- **Added but not run locally:** an on-device parser smoke in `OfficeTests.kt` (DOCX text/table, XLSX sheet/cell, PPTX slide text with Android's pull parser) emitting `office-parser: PASS` for `scripts/smoke_ui.py`, and deterministic `/home/pocket-fixture/office/{report.docx,budget.xlsx,deck.pptx}` fixtures generated with Python `zipfile` in `scripts/ci_ssh_fixture.sh`. No emulator was started for this phase.
- **NOT VERIFIED:** a real Android WebView with the Phase 1 `PreviewServer` (the preview-87 integration branch wires Office images through it, but the `blockNetworkLoads=true` WebView gate is still device-only), real Word/Excel/PowerPoint files from Microsoft Office/WPS, emulator/device rendering, and typography/layout fidelity. Office rendering is intentionally reading-level: complex columns/floating anchors, themes, charts, SmartArt and East-Asian font substitution may differ from the desktop application. No emulator was run concurrently with other agents.

---

# v0.6.0 CC Switch model switching (2026-10-20, preview-87)

- Added read-only `ccswitch`/`providers` and guarded `ccswitchSwitch` bridge ops for Claude and Codex. Provider listing returns names, model slots and the current marker only; tokens, keys, base URLs, full settings config and arbitrary paths are never returned. Switching refuses official/no-config providers, backs up every replaced file 0600, merges common + provider config while preserving user fields, writes atomically 0600, updates `~/.cc-switch/settings.json` and `providers.is_current`, and never restarts a running Agent.
- PASS: 11 new Python tests in `tests/test_ccswitch.py` (temporary HOME and fake SQLite DB): redaction, current detection (settings.json + DB), Claude/Codex merge rules, 0600 backups/atomic outputs, invalid app/ids, official/empty refusal, missing/corrupt DB, bad common config, hook/model-slot replacement, no-secret responses, limited TOML reader vs stdlib. No test opens the real `~/.cc-switch`, `~/.claude` or `~/.codex`.
- PASS: `scripts/test_ccswitch_ui.cjs` (add to `npm test`): opens the sheet from the conversation menu, Claude/Codex tabs, current highlight, model slots, refresh, official rows disabled, confirmation stating new sessions only, Claude and Codex switch calls, friendly missing-CC-Switch state, dark 320 px and tablet layouts with no overflow, and no page errors. Fixture responses include token/base-URL fields that must not render.
- Read-only check on this workstation: CC Switch 3.20.2's `ccswitch --help`, `provider list` and `provider current` printed nothing while the GUI was running, so no official CLI was used. A **copy** of the real DB/settings/configs in a temporary home listed 15 Claude/Codex providers (DeepSeek current for Claude, Codex `default` official), switched Claude and Codex on the copy, and verified token absence, status-line preservation, Codex user projects/tui/mcp preservation and 0600 outputs. The real files were not switched.
- NOT VERIFIED: a real phone-triggered switch against the user's live config (deliberately avoided), physical handset, or the CC Switch GUI refreshing while locked. See SECURITY.md for the direct-config path and its limits.

# v0.4.0 terminal and missing-history fixes (2026-10-15)

- Added a persistent SSH PTY view with bundled xterm.js, resizing, UTF-8 byte streaming, direct keyboard and explicit line submission. Returning to the list preserves the shell; disconnect/explicit close ends it. No reconnect or input replay.
- Added ordinary Herdr panes across all workspaces with recent output snapshots, explicit target checks, text/run/key input and durable request receipts. The app does not close shared panes.
- Fixed the actual login password dialog: remember-password checkbox is present there, and successful authentication saves the secret encrypted. Failed authentication does not replace the stored password. Version and save state are visible under My Connection.
- Fixed history discovery beyond Herdr's optional session ID: exact native resume IDs, transcript paths/FDs, authorized ch-cli SSH route discovery; clear candidates when no unique binding exists. Fixed large internal tails, cross-window pagination and duplicate rollouts for the same thread. Read errors now remain visible with a retry action.
- PASS: 40 Python bridge regressions. Browser checks cover remote history without a Herdr ID, remote picker context, the actual connection dialog's remember request, terminal views, stale-target/draft isolation, narrow/landscape layouts and reduced motion. Local Android debug and instrumentation builds pass.
- Read-only current-workstation check: 10 live panes; 5 reliably auto-associated (1 Herdr ID, 2 explicit native resume IDs, 2 unique remote route threads). The other 5 expose readable candidates, not a claim that the first candidate belongs to the active pane. No real Agent or ordinary live terminal received test input.
- Remote reads use existing SSH routing with strict host-key verification and only the authorized Codex/Claude history roots. No provider login files, remote installers or remote cache writes. The phone's SSH account view remains about the directly connected SSH user.
- NOT VERIFIED: Physical handset, the user's Sakura Frp path, or input delivery to a real Herdr pane. Do not equate fixture SSH checks with those paths.

Validated source: `d3d69ea`. [Successful full CI](https://github.com/HFO4AR/herdr-pocket/actions/runs/38701840215) and [signed preview-17](https://github.com/HFO4AR/herdr-pocket/releases/tag/preview-17).

- PASS: Android lint/debug/release builds; emulator connected to isolated OpenSSH fixture with a pinned host key, installed the exact bundled bridge over SFTP, read synthetic history over SSH, and verified PTY UTF-8/cwd/resize/Ctrl+C/stale-target/duplicate-input behavior.
- PASS: Real Android Keystore persistence, process restart, connection dialog remember checkbox, chat/history/tools/child navigation, rotation, SSH and Herdr terminal pages and demo input isolation. Native terminal screenshots inspected.
- PASS: Downloaded published APK is `0.4.0-dev.17` / code 117; SHA-256 `170cf7ec5fd36befaee6cdd43cb54ab1cae81f19d97f17507f80833096a88107` matches the release checksum and `apksigner` validates the persistent release certificate.
- During verification, UI automation initially observed a not-yet-ready Android accessibility tree; observations now retry against a fresh dump, never replaying input. A terminal CSS class collision was corrected after inspecting browser screenshots.

---

# v0.3.0 chat and Host-style validation (2026-10-15)

Validated source: `9edfe3c`. [CI and automatic release](https://github.com/HFO4AR/herdr-pocket/actions/runs/38696764336).

- Host App default light/coral style: warm paper background, coral selections, ink primary actions, shared font order and 10/14/20 px geometry; mobile chat layout and touch targets remain. Dark theme selection is not included.
- PASS: 24 Python bridge regressions covering read-only history parsing/pagination, parent-child links, path boundaries, tool results and existing mutation safeguards.
- PASS: Browser tests for saved-device form, chat, older history, tools/results, independent child records, draft retention, explicit history binding when Herdr session ID is absent, 320 px width, landscape/tablet and reduced motion. Browser screenshots were visually inspected.
- PASS: Local Android debug and instrumentation APK builds.
- Local read-only checks parsed Codex and Claude records including tool outputs and parent-child metadata. The bridge only reads history roots; account information is SSH username/hostname only. No provider login files were read and no real Agent received prompts or keys.
- NOT VERIFIED: Physical phone, real APK SSH/SFTP operations, prompt/key delivery or foreground polling over the user's Sakura Frp tunnel. The offline tests do not certify those paths.
- Saved devices and opted-in passwords survive process restart using Android Keystore AES-GCM. Active SSH connections and in-memory drafts still end on process death. Child/archive views are read-only; sending requires a validated live pane.

- PASS: CI Android lint/debug/release builds and API 35 emulator: two real Keystore tests, process restart with saved device/password, chat/history pagination, command results, child isolation, draft retention, keyboard, rotation and SSH info. Native chat, keyboard and landscape screenshots inspected.
- PASS: Automatic signed [preview-14 release](https://github.com/HFO4AR/herdr-pocket/releases/tag/preview-14). APK SHA-256: `956bc8566bcc180bf8750fee493b9454692f79efb0362ab12b65a95afd36603d`; signing certificate matches the persistent release key documented in SECURITY.md.

---

# v0.2.0 redesign validation (2026-10-14)

Validated source: `97ded4a`. [Successful CI and automatic release](https://github.com/HFO4AR/herdr-pocket/actions/runs/38563814065).
[Signed preview APK](https://github.com/HFO4AR/herdr-pocket/releases/tag/preview-7).

- PASS: 12 bridge unit tests; local debug build; cloud Android lint and debug/release builds.
- PASS: API 35 emulator checked connection form validation, demo session selection, Agent list, output refresh, visible composer above keyboard, safe demo send, hierarchical back navigation, draft retention, rotation and search empty state.
- PASS: Actual emulator screenshots inspected: portrait list/output, software keyboard and landscape. See `screenshots/` (offline demo data only).
- PASS: Dedicated signed release APK independently downloaded; `apksigner verify --print-certs` and SHA-256 checksum verified. Public signing certificate is documented in SECURITY.md.
- PASS: GitHub Actions automatically published `preview-7` only after all checks passed. Main pushes produce signed preview releases; `v*` tags produce versioned releases.
- Fixed during verification: font constants rejected by lint; demo polling overwrote send feedback; toolbar alignment and default button shadows.
- NOT VERIFIED: This version on a physical phone, real APK SSH/SFTP operations, real foreground polling, or prompt/key delivery through the user's tunnel. No real Agent received test input.
- Rotation preserves the Activity; process death still disconnects and discards in-memory credentials/drafts. Terminal output remains a recent plain-text snapshot, not full conversation history.

---

# Initial validation (2026-10-13)

- PASS: 12 Python bridge unit tests. Covers argument isolation, plain-text terminal output, protocol validation, session existence, agent replacement, busy-state refusal, allowed keys, duplicate/conflicting request IDs, and unknown outcomes.
- PASS: Android debug APK build with JDK 17 / Gradle 8.13 / AGP 8.11.0 / SDK 35.
- PASS: Packaged bridge bytes match the source exactly; third-party license files are bundled. The APK passes `apksigner verify` (v2 development signature).
- PASS: Manual content-addressed bridge install, protocol hello and session listing on the development host.
- PASS: Read-only bridge session discovery, agent listing, and current-agent output retrieval against Herdr 0.8.2 on Linux. No live Agent received test prompts or keys.
- PASS: GitHub Actions built the APK and ran Android lint successfully on source commit `8b27348`. [CI run](https://github.com/HFO4AR/herdr-pocket/actions/runs/38422527172). Local lint downloads were blocked by a Google Maven network timeout; independent CI completed them.
- PASS: Cloud Android API 35 emulator installed and launched the APK; checked connection-form validation, demo session selection, Agent list, output and refresh. Actual screenshots were inspected and a clipped multiline card title was fixed, then re-tested. See `screenshots/`. The local emulator 36.4.9 crashed before App installation; the independent cloud emulator supplied UI evidence.
- NOT VERIFIED: Physical Android device, real SSH login from the APK, SFTP install from the APK, prompt/key delivery from a phone, or the user's port-forwarding service with this APK.

This is an experimental first release, not production acceptance. Do not infer physical-device safety, background notifications, or full transcript synchronization from automated tests.
