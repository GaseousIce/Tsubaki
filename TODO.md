# TODO — audit follow-ups

Findings from a best-practices / issue audit of the codebase. Nothing here is
implemented yet. Citations are `path:line` against commit `72c6f2f`, so line
numbers will drift — search by symbol if a link no longer lands.

Priority: **P1** = correctness/security bug or data loss, **P2** = reliability,
performance or privacy, **P3** = hygiene/maintainability.

Quick index: [P1](#p1) · [P2](#p2) · [P3](#p3) · [Already good](#already-good)

---

## P1

### 1. Persistent alert buttons are never re-registered — they die on restart

- **What:** `PhishingAlertView` is a `timeout=None` persistent view with fixed
  `custom_id`s (`phish_pardon:<id>`, `phish_ban:<id>`, `phish_allow:<id>`), but
  the bot never calls `bot.add_view(...)` anywhere in `src/`.
- **Why:** Discord only routes clicks to persistent views if they are
  re-registered at startup. After any redeploy or a Render spin-down/restart,
  Pardon / Ban / Allow on older alert messages fail with "This interaction
  failed." This is a live bug, not a style issue.
- **Where:** `src/anti_phishing/actions.py:192` (view), `:201`
  (`timeout=None`), `:211`, `:220`, `:232` (custom_ids), `:584` (instantiation).
  Startup wiring lives in `src/main.py:126-139` (`setup_hook`).
- **Fix:** register the view once in `setup_hook` (or `on_ready` with an
  `is_running`-style guard). Because `custom_id` embeds the member id, either
  register one view instance per member (impractical) or move member/URL context
  out of `custom_id` and read it from the message being clicked.

### 2. Allow/blocklist decisions are global, not per-guild

- **What:** three separate leaks of guild scope:
  1. `allow_callback` mutates the process-global `domain.allowed` and deletes
     domains from the global `custom_blocklist`.
  2. The allow decision lives only in memory (`domain.allowed`), so it is lost
     on restart.
  3. Rate-limit detection auto-writes every extracted URL into the global
     blocklist.
- **Why:** a moderator in one guild silently unblocks a URL for every guild the
  bot serves (1), the unblock silently reverts after a restart (2), and anyone
  can get an arbitrary benign URL blocklisted for all guilds by posting it in 3
  channels (3). All three are cross-tenant trust violations.
- **Where:** `src/anti_phishing/actions.py:322-361` (`allow_callback`),
  `:347` (`domain.allowed.add`), `:340` (`db.remove_from_blocklist`),
  `src/anti_phishing/domain.py:15` (`allowed` global), `:331`, `:342`, `:353`,
  `:396` (checks against the global), `src/anti_phishing/__init__.py:112-121`
  (rate-limit auto-block), `src/db.py:311` (`add_to_blocklist`),
  `src/db.py:342` (`remove_from_blocklist`).
- **Fix:** store allow entries per guild (a new table, or a
  `guild_configs` key like `allowed_domains`), keep blocklist sources tagged
  per guild, and require moderator confirmation before persisting auto-blocked
  URLs instead of writing them on first detection.

### 3. Internal exception text is shown to Discord users

- **What:** several user-facing error messages interpolate the raw exception.
- **Why:** exception strings can contain DB URLs, HTTP internals, or upstream
  API responses. Log the detail, show a generic message.
- **Where:** `src/commands.py:379`, `src/setup.py:176`,
  `src/anti_phishing/actions.py:288` (pardon), `:320` (ban), `:362-364` (allow).
  The permission-specific branches already do this correctly, e.g.
  `src/anti_phishing/actions.py:316`.
- **Fix:** `logger.exception(...)` for detail + `"❌ Failed to ..."` in the
  reply, matching the existing `discord.Forbidden` branches.

---

## P2

### 4. N+1 database round-trips on the hot message path

- **What:** for every human message containing links,
  `find_in_blacklists` issues one `get_blocklist_source` query per hostname
  candidate **and** per full URL, and `check_typosquats` re-`SELECT`s the entire
  `typosquat_patterns` table.
- **Why:** Turso is HTTPS, so this is seconds of latency and unnecessary read
  cost under load. The typosquat table never changes at runtime, so re-reading
  it per message is pure waste.
- **Where:** `src/anti_phishing/domain.py:323-360` (`find_in_blacklists`),
  `:346` and `:356` (per-candidate queries), `:366-388` (`check_typosquats`),
  `:379` (`SELECT pattern, target_domain FROM typosquat_patterns`),
  `src/db.py:330` (`get_blocklist_source`).
- **Fix:** one `WHERE domain IN (...)` batch query; cache typosquat patterns in
  memory with a TTL (mirrors the guild-config cache pattern in `src/db.py`).

### 5. `detection_log` stores full message content with no retention

- **What:** `log_detection` persists the full message text plus attachment URLs,
  and nothing ever deletes rows.
- **Why:** privacy/data-minimization problem (retaining user content forever)
  and unbounded growth on a free Turso tier.
- **Where:** `src/db.py:263-278` (`log_detection`), `:95-96` (`content`,
  `attachments` columns), `:118` (dynamic column migration).
- **Fix:** add a retention window and a periodic prune (there are already hourly
  loops to hang it on), or hash/truncate stored content.

### 6. Startup blocks on the blacklist fetch while `/health` returns 503

- **What:** `setup_hook` awaits `fetch_official_blacklist` before login
  completes, with retries and exponential backoff; the health endpoint returns
  `503` until `bot.is_ready()`.
- **Why:** a slow GitHub outage can push startup past Render's health-check
  grace window and get the service killed. The refresh loop already covers
  steady-state, so blocking startup buys nothing.
- **Where:** `src/main.py:139` (`await fetch_official_blacklist(...)`),
  `src/anti_phishing/domain.py:156-205` (`fetch_official_blacklist`, retry loop
  at `:164`, backoff at `:175`), `src/main.py:49-56` (503 when not ready).
- **Fix:** kick the initial fetch into a background task (`bot.loop.create_task`)
  and let the refresh loop own it.

### 7. Unbounded `_guild_locks` growth

- **What:** one `asyncio.Lock` is created per guild and only removed when the
  config cache is explicitly cleared.
- **Why:** the config cache is capped at 1000 but the lock dict is not, so it
  grows without bound over the bot's lifetime (and never shrinks on
  `on_guild_remove`, which doesn't exist).
- **Where:** `src/db.py:14` (`_guild_locks`), `:26-29` (creation), `:51`, `:54`
  (only eviction points).
- **Fix:** reuse the config cache eviction policy, use a `WeakValueDictionary`,
  or prune on `on_guild_remove`.

### 8. Logging is conflated and overly verbose

- **What:** every module except `db.py` logs to the `"discord"` logger, and
  `bot.run` is called with `log_level=logging.DEBUG`.
- **Why:** application logs are indistinguishable from discord.py's own, and
  DEBUG fills the 5 MB rotating file fast (see `src/main.py:28-35`).
- **Where:** `src/commands.py:11`, `src/channel_clear.py:11`, `src/setup.py:10`,
  `src/anti_phishing/actions.py:11`, `src/anti_phishing/commands.py:8`,
  `src/anti_phishing/domain.py:12`, `src/anti_phishing/__init__.py:12`,
  `src/main.py:34`; level set at `src/main.py:35`, overridden at
  `src/main.py:218`.
- **Fix:** dedicated `"tsubaki"` logger for app modules, `log_level=logging.INFO`,
  keep `db.py`'s `"tsubaki.db"` convention.

### 9. No CI

- **What:** `.github/` contains only `copilot-instructions.md`; nothing runs
  ruff, pytest, or coverage on push/PR.
- **Why:** local state is good (ruff clean, 491 tests, ~90% coverage) but
  nothing enforces it, so regressions can land silently.
- **Where:** `.github/` (no `workflows/`).
- **Fix:** a GitHub Actions workflow running `uv sync`, `ruff check`,
  `ruff format --check`, `pytest`.

---

## P3

### 10. Lint selection is too narrow

- **What:** `ruff.toml` selects only `E`, `F`, `I`. Running
  `--select B,S,UP,SIM,ASYNC,RUF` surfaces 49 issues already.
- **Why:** misses bugbear correctness checks and modernization; the count proves
  they'd fire.
- **Where:** `ruff.toml:5` (`select = ["E", "F", "I"]`). Breakdown: 32
  `RUF001` (ambiguous unicode — mostly intentional kaomoji/homoglyph maps), 4
  `RUF005`, 2 each `SIM102`/`UP017`/`SIM103`/`S110`, and singles for
  `ASYNC109`, `S104`, `SIM108`, `SIM110`, `SIM105`.
- **Fix:** enable `B`, `UP`, `SIM`, `ASYNC` with targeted ignores; leave `S`
  out until the noise is triaged.

### 11. Test-only compatibility code in production

- **What:** `TrackerDict` int-key shims, `rate_limit_check`'s multi-arity
  positional dispatch, and `AntiPhishingConfig.__getattr__`'s
  `blacklist_refresh_hours` alias all exist to satisfy legacy tests.
- **Why:** they make the real public API ambiguous (which signature is
  canonical?) and hide accidental misuse.
- **Where:** `src/anti_phishing/rate_limit.py:5-56` (`TrackerDict`),
  `:98` (`rate_limit_check`), `src/config.py:67-83` (`__getattr__` alias),
  `:33`/`:40` (constructor param).
- **Fix:** update the tests to the canonical API and delete the shims.

### 12. Duplicated helpers

- **What:** `_is_image_attachment` and `_resolve_gallery_url` are copy-pasted;
  `_format_duration` exists twice with different output; the test-embed builder
  mirrors `handle_detection` embed construction.
- **Why:** the copies will diverge (they already did for `_format_duration`).
- **Where:** `src/commands.py:20-41` vs `src/anti_phishing/actions.py:25-46`;
  `src/setup.py:137` vs `src/anti_phishing/commands.py:11`;
  `src/commands.py` `_build_test_log_embeds` vs
  `src/anti_phishing/actions.py:handle_detection` (`:426`, `:467`).
- **Fix:** move shared helpers into one module (e.g. `src/utils.py`) and import.

### 13. Broad `except Exception` around Discord API calls

- **What:** ~30 `except Exception` sites, several wrapping Discord calls where
  `Forbidden` / `NotFound` / `HTTPException` are the real cases, plus silent
  `except Exception: pass`.
- **Why:** catches programming errors that should surface, and the silent passes
  swallow real failures.
- **Where:** examples `src/commands.py:283`, `src/setup.py:25`,
  `src/anti_phishing/domain.py:305`, `:429`; silent `pass` at
  `src/anti_phishing/actions.py:434-435` and `src/commands.py:97-98`.
- **Fix:** narrow to the Discord exception hierarchy; log then re-raise for
  unexpected types.

### 14. Docs contradiction: does missing Turso config crash startup?

- **What:** `AGENTS.md` and `README.md` say missing Turso vars crash/fail
  startup, but `main.py` catches the migration error and runs degraded.
- **Why:** contributors get conflicting instructions about failure mode.
- **Where:** `AGENTS.md:26`, `README.md:71` vs `src/main.py:116-121`.
- **Fix:** pick the actual behaviour (degrade + warn) and document it in both.

### 15. `.env.example` drift

- **What:** `PORT` and `GROQ_MODEL` are documented in the README but missing
  from `.env.example`.
- **Where:** `.env.example`; `README.md` (Optional section);
  `src/main.py:78` and `:215-218` (`PORT`), `src/groq_service.py` (`GROQ_MODEL`).
- **Fix:** add both as commented-out optional entries.

### 16. `get_auto_clear_targets` warns on every hourly tick

- **What:** an invalid stored `auto_clear_hour_utc` logs a warning each hour the
  loop runs.
- **Why:** log spam for a condition that is already silently corrected.
- **Where:** `src/db.py:252-254`, loop in `src/channel_clear.py:289-301`.
- **Fix:** clamp silently or warn once (e.g. log at debug after the first hit).

### 17. `/test` channel scan is slow and rate-limit-prone

- **What:** resolving a bare message id tries every text channel sequentially
  and skips announcement channels.
- **Why:** O(channels) API calls per lookup; in large guilds this is slow and
  burns the rate limit.
- **Where:** `src/commands.py:99-107` (`for ch in guild.text_channels`).
- **Fix:** ask for the channel explicitly, or search a bounded set (e.g. only
  channels the caller can read, capped).

### 18. pytest `asyncio_default_fixture_loop_scope` unset

- **What:** pytest-asyncio emits a deprecation warning on every run.
- **Where:** `pyproject.toml:23-27` (`[tool.pytest.ini_options]` lacks the key).
- **Fix:** set `asyncio_default_fixture_loop_scope = "function"`.

### 19. No `on_guild_remove` cleanup

- **What:** leaving a guild leaves its config row (and, via #7, its lock) in
  memory/DB.
- **Where:** `src/anti_phishing/__init__.py:141` has `on_guild_join`; no
  counterpart.
- **Fix:** add `on_guild_remove` to delete the config row and drop the lock.

### 20. No LICENSE, no type checking

- **What:** no `LICENSE` file and no mypy/pyright config; type hints are sparse
  and `bot` is untyped.
- **Where:** repo root; `pyproject.toml`.
- **Fix:** add a LICENSE (match intent), and introduce pyright/mypy in
  non-strict mode, growing coverage over time.

---

## Already good

Worth preserving while fixing the above:

- Parameterized SQL throughout — no string interpolation of user data
  (`src/db.py`).
- Cached, copied guild configs — no cross-guild mutation via the cache
  (`src/db.py:142-200`).
- Graceful DB-degradation path (`src/main.py:116-121`,
  `src/anti_phishing/__init__.py` recovery loop).
- Ruff clean, 491 tests, ~90% coverage, including SimCord e2e.
- No tracked secrets — `.env`, `logs/`, caches all ignored (`.gitignore`).
