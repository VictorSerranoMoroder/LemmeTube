# Phase 4 progress

- [x] T1  Inspect the code listed in section 1 and write the plan in Notes
- [x] T2  Users schema: is_admin + is_active columns, idempotent migration, admin promotion + tests
- [x] T3  Bootstrap/setup create admins; disabled users rejected (cookie + Basic) + tests
- [x] T4  Admin invariants in the service layer (last admin, self-protection) + tests
- [ ] T5  /api/users router (list, create, patch, reset password, delete) with 403/401 + tests
- [ ] T6  manage_users.py: --admin, promote/demote, enable/disable, list column + tests
- [ ] T7  Jobs schema: user_id column, migration to the first admin, DownloadJob.user_id persisted + tests
- [ ] T8  Ownership enforced on all downloads endpoints (404 for others, admin ?all=true, admin can cancel/delete any user's video) + tests
- [ ] T9  AUTH_ENABLED=false keeps the pre-phase behaviour + tests
- [ ] T10 MAX_ACTIVE_DOWNLOADS_PER_USER setting + atomic per-user limit (429) + concurrency tests
- [ ] T11 User deletion cascades: cancel active jobs, delete files, jobs and sessions + tests
- [ ] T12 Expose username/is_admin/limit/active count to the frontend
- [ ] T13 Frontend header (username, admin badge) + limit counter + 429/401 handling + JS tests
- [ ] T14 Frontend admin Users panel + "all users' downloads" toggle with owner labels and cancel/delete on others' videos + JS tests
- [ ] T15 Config, docker-compose.yml and README.md updated
- [ ] T16 Full test suite green; review the diff for security issues and leaks of other users' data
- [ ] T17 Verify the definition of done (section 12) item by item and record the evidence in Notes

## Notes

### Iteration 1 (T1) — baseline
- Baseline: `.venv/bin/python -m pytest -q` → 319 passed (~20 s). The JS tests
  (`node --test tests/js/*.test.mjs`) run from `tests/test_frontend.py`, so
  pytest alone covers both. Node is installed (/usr/bin/node).
- Ralph harness caveat: `.ralph/ralph-loop.state.json` has maxIterations=10 but
  there are 17 tasks and the prompt allows one task per iteration. The loop
  will run out before T17 unless a human raises maxIterations (or restarts it).

### Findings from inspection
- `src/services/user_repository.py`: `users`/`sessions` created with
  `CREATE TABLE IF NOT EXISTS` in `open()` inside one `BEGIN IMMEDIATE`.
  `User` is a frozen dataclass (id, username, password_hash, created_at,
  last_login_at). `delete_user(username)`; sessions have FK ON DELETE CASCADE
  (foreign_keys=ON). `get_session_user` joins users.
- `src/services/job_repository.py`: owns `PRAGMA user_version` (SCHEMA_VERSION=1).
  Column list `_COLUMNS` drives the UPSERT and `_from_row`.
- `src/services/auth.py`: `AuthService.open()` → repo.open, purge sessions,
  `_bootstrap_admin()`. `create_first_user` uses `only_if_empty`.
  `authenticate()` is used both by login and by Basic auth in the middleware.
- `src/api/auth.py`: `AuthMiddleware` stores the `User` in
  `scope["state"]["user"]` (→ `request.state.user`). When AUTH is disabled,
  `app.state.auth is None` and no user is set. `/api/auth/status` returns
  `AuthStatus(auth_enabled, authenticated, username, setup_required)`.
- `src/services/download_manager.py`: one `RLock`; `create_job(url)` checks
  `max_queued_downloads` under the lock → `QueueFullError` → 429.
  `delete_job` on an active job only cancels (job stays, status cancelled).
  `_recover()` loads all jobs from the repository at startup.
- `src/api/downloads.py`: handlers call manager methods by job_id only;
  `/health` returns aggregate counts only (no job details) — fine for non-admins.
- `src/main.py`: creates `AuthService` in the lifespan, then `DownloadManager`.
  Both open the same DB file through separate connections. Job repo opens
  after auth repo (auth.open() runs first).
- Frontend: `api.js` `ApiClient.request` already calls `onUnauthorized` on 401
  for non-auth paths; `app.js` sets `#user-name` from `/api/auth/status`.
- Tests: `conftest.py` `settings` has auth_enabled=False; `auth_settings`
  enables it. `tests/test_auth.py` holds auth tests; `tests/test_cli.py` CLI.

### Plan
1. T2: `user_repository.py` — add `is_admin`/`is_active` to the CREATE TABLE,
   plus `_migrate()` in `open()` (same transaction): `PRAGMA table_info(users)`
   → `ALTER TABLE ADD COLUMN` when missing. Promotion runs in `open()` too
   (repository gets an optional `admin_username` hint from AuthService):
   if users exist and no `is_admin=1 AND is_active=1` row → promote
   ADMIN_USERNAME account if present, else lowest id; log `user_promoted`.
   Extend `User` with `is_admin: bool = False`, `is_active: bool = True`.
   Add repo methods: `set_admin`, `set_active`, `count_active_admins`,
   `delete_user_by_id`.
2. T3: bootstrap → create/ensure `is_admin=1` (and active); setup →
   `create_user(..., is_admin=True, only_if_empty=True)`. `authenticate()`
   rejects `is_active=0` with the same AuthError (after dummy verify);
   `get_session_user` filters `users.is_active = 1`; `set_active(False)`
   deletes sessions. `/api/auth/status` gets `is_admin`.
3. T4: `AuthService` methods `set_user_flags(actor, user_id, is_admin, is_active)`,
   `admin_reset_password`, `delete_user(actor, user_id)` raising
   `AdminInvariantError`. Last-admin check atomic in SQL (single UPDATE with
   a `WHERE (SELECT COUNT(*) ... ) > 1` guard) so concurrent demotes can't
   remove the last admin.
4. T5: `src/api/users.py` router with `require_admin` dependency (403 for
   non-admin), Pydantic models, mounted in `main.py`. Delete goes through a
   service that will later (T11) cascade jobs via the manager.
5. T6: CLI subcommands; CLI uses repo + the same invariant helpers with
   actor=None.
6. T7: `jobs.user_id` (INTEGER NULL + index), bump job SCHEMA_VERSION to 2 with
   `PRAGMA table_info` guard; migrate NULL owners to the first admin (lowest-id
   active admin) when users table exists. `DownloadJob.user_id`.
7. T8: manager methods take an `Actor`/`owner` (user_id, is_admin); a single
   `_get_owned(job_id, actor, allow_admin)` helper; API dependency
   `get_current_user` → `Actor`. Admin delete of another user's active job =
   cancel + delete (removes file + job), logs `job_deleted_by_admin`.
8. T9: auth disabled → implicit local admin Actor with user_id=None that sees
   all jobs (incl. NULL-owner jobs); jobs created with user_id NULL.
9. T10: setting + check inside `create_job` lock (`UserLimitError` → 429).
10. T11..T17 as listed.

### Iteration 2 (T2) — done
- `user_repository.py`: `is_admin`/`is_active` in CREATE TABLE; `_migrate()`
  (PRAGMA table_info guard + ALTER TABLE) and `_ensure_admin()` run inside the
  `open()` transaction. Promotion rule when users exist but no *active* admin:
  ADMIN_USERNAME account (case-insensitive) → oldest active user → oldest user
  (re-enabled). Logged as `user_promoted` (actor=migration).
- `User` dataclass gained `is_admin: bool = False`, `is_active: bool = True`.
- `UserRepository(db_path, admin_username=...)`; AuthService and
  manage_users.py pass `settings.admin_username`.
- `core/config.py` JsonFormatter/TextFormatter `_EXTRA` now also includes
  `username`, `actor`, `owner` (for the audit log events of later tasks).
- New tests: `tests/test_roles.py` (9 tests). Suite: 328 passed.
- Side effect to remember for T6: the existing CLI test in test_auth.py adds
  "bob" then reopens the repo → bob is promoted to admin; deleting bob is
  then deleting the last admin. T6 must update that test (CLI must refuse to
  delete the last active admin) and record it here.
- NOT yet done (belongs to T3/T4): repo methods set_admin/set_active/
  count_active_admins/delete_user_by_id, bootstrap/setup as admin,
  disabled-user rejection, `is_admin` in /api/auth/status.

### Iteration 3 (T3) — done
- `UserRepository.create_user(..., is_admin=False)`; new raw repo methods
  `set_admin(user_id, bool)` and `set_active(user_id, bool)` (disabling deletes
  all the user's sessions). No invariant checks in the repo: T4 puts them in
  `AuthService` (atomic SQL guard still to do there).
- `get_session_user` filters `users.is_active = 1` (belt and braces: a
  disabled user's session is rejected even if a session row survives).
- `AuthService.authenticate`: verifies the hash, then `ok = ... and
  user.is_active` → same `AuthError("Invalid username or password")` as a
  wrong password (covers login + HTTP Basic in the middleware).
- `_bootstrap_admin`: creates the account with `is_admin=True`; an existing
  ADMIN_USERNAME account is promoted + re-enabled at every start-up (with or
  without ADMIN_PASSWORD) — logged `user_promoted` / `user_enabled`
  (actor=bootstrap). Document in README (T15): the env account cannot stay
  disabled/demoted across restarts; it is a recovery path.
- `create_first_user` (setup) creates an admin.
- `/api/auth/status` now has `is_admin` (auth disabled → `is_admin: true`,
  implicit local admin). Updated the two exact-dict assertions in
  `tests/test_auth.py` (`test_auth_disabled_keeps_api_open`,
  `test_first_run_setup_flow`) to include `is_admin` — new required field.
- Tests added to `tests/test_roles.py` (7). Suite: 335 passed.

### Iteration 4 (T4) — done
- Repo (`user_repository.py`): `count_active_admins()`,
  `update_flags_guarded(user_id, is_admin=, is_active=)` and
  `delete_user_guarded(user_id)`. Each is ONE statement in its own
  `BEGIN IMMEDIATE` with a `WHERE ... OR EXISTS(other active admin)` guard, so
  the last-admin check is atomic across connections (tested with two
  AuthService instances demoting each other concurrently). Returns False when
  refused or user missing. Disabling via update_flags_guarded purges sessions.
- Service (`auth.py`): `UserNotFoundError`, `AdminInvariantError`,
  `LAST_ADMIN_MESSAGE`. `create_user(username, pw, *, is_admin=False,
  actor=None)` (logs `user_created` when actor given). Admin ops take
  `actor: User | None` (None = CLI, skips self-protection, still bound by the
  last-admin guard): `set_user_flags`, `admin_reset_password` (signs out all
  sessions, logs `password_reset`), `check_can_delete` (pre-check to call
  BEFORE cascading jobs in T11), `delete_user` (account + sessions only; jobs
  are the caller's job — T5/T11 must call manager cleanup between
  check_can_delete and delete_user). Logs user_promoted/demoted/enabled/
  disabled/deleted with `actor`.
- Raw `repo.set_admin` / `set_active` / `delete_user(username)` remain
  unguarded (used by bootstrap and old CLI code); T6 should switch the CLI to
  the guarded service methods.
- Tests: 7 new in `tests/test_roles.py`. Suite: 342 passed.
