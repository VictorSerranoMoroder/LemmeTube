# PROMPT_PHASE_4.md
# Phase 4: User Management, Ownership and Per-User Limits

## Objective

Turn the YouTube Downloader into a multi-user application.

Every user authenticates with a password. Only the admin can create users. Each
download belongs to the user who submitted it. No user may have more than 5
active downloads (pending or downloading) at the same time.

This phase builds on Phases 1, 2 and 3.

Do not unnecessarily rewrite working backend or frontend components.

---

## 0. How to work in this loop (read first, every iteration)

This prompt runs repeatedly in a loop. You start each iteration without memory
of the earlier ones. The repository and the progress file are your only memory.

Every iteration:

1. Read `.ralph/phase4_progress.md`. If it does not exist, create it. Copy the
   task list from section 11 into it with every box unchecked, then add a
   `## Notes` section.
2. Read the `## Notes` section. It holds decisions and findings from earlier
   iterations.
3. Run the full test suite (`./run_tests.sh`, or `.venv/bin/python -m pytest`
   plus the JS tests in `tests/js/`) to see the current state.
4. If tests fail, fix that first, before you start a new task.
5. Pick the **first unchecked task**. Work on that task only. Do not start a
   second task in the same iteration.
6. Implement it, including its tests.
7. Run the full test suite again. Mark the task done (`- [x]`) only when the
   task works and every test passes.
8. In `## Notes`, record anything the next iteration needs: decisions made,
   files touched, known problems, and the exact reason a task is blocked.
9. Stop the iteration.

Rules:

- Never mark a task done that you have not verified with tests.
- Never delete or weaken existing tests to make them pass. If an existing test
  conflicts with a Phase 4 requirement, update it so it reflects the new
  required behaviour, and record that in Notes.
- If a task is blocked by something only a human can fix, write
  `BLOCKED: <reason>` under the task in the progress file and move on to the
  next task.
- If the same task fails three iterations in a row, mark it `BLOCKED` and
  explain why in Notes.
- Do not reorganise the project structure.
- When every task in section 11 is checked and the definition of done
  (section 12) is verified, output exactly:

      <promise>PHASE4_COMPLETE</promise>

  Do not output this string under any other circumstances, even to say that
  the phase is not complete yet.

---

## 1. Existing state (do not rebuild)

The following features already exist. Reuse and extend them. Do not replace
them:

- `src/services/user_repository.py`: SQLite `users` and `sessions` tables in
  the same database as the jobs.
- `src/services/auth.py`: `AuthService`, scrypt password hashing
  (`src/core/passwords.py`), username validation, login throttling, session
  creation and expiry, and admin bootstrap from `ADMIN_USERNAME` /
  `ADMIN_PASSWORD` / `ADMIN_PASSWORD_FILE`.
- `src/api/auth.py`:
  - Login, logout, status, first-run setup and password-change endpoints.
  - An HttpOnly session cookie.
  - HTTP Basic support for scripts.
  - The authentication middleware and `PUBLIC_PATHS`.
- `src/manage_users.py`: a CLI with `list`, `add`, `passwd` and `delete`.
- `src/static/login.html` and `src/static/js/login.js`.
- `AUTH_ENABLED`, `SESSION_TTL_HOURS` and `COOKIE_SECURE` settings.
- `MAX_QUEUED_DOWNLOADS`, a global limit that returns HTTP 429.

What is missing, and is the scope of this phase:

- There is no concept of an admin. Every user is equal.
- Jobs have no owner. Every user sees and controls every download.
- There is no per-user active-download limit.
- There is no admin user-management API or UI.

Before you implement anything in the first iteration, inspect these files and
write a short plan in the Notes section.

---

## 2. Roles

- Add an `is_admin` flag to the `users` table (`INTEGER NOT NULL DEFAULT 0`).
- Add an `is_active` flag to the `users` table (`INTEGER NOT NULL DEFAULT 1`).
- Migrate existing databases in place, without losing data:
  - Use `ALTER TABLE` guarded by a check of `PRAGMA table_info`, or a schema
    version.
  - In an existing database that has no admin, promote the
    `ADMIN_USERNAME` account. If there is none, promote the oldest user
    (lowest `id`).
  - Log the promotion.
- The account bootstrapped from `ADMIN_USERNAME` is always an admin.
- The account created through first-run `/api/auth/setup` is an admin.
  Setup stays available only while there are zero users.
- Expose `is_admin` on the `User` model and in `/api/auth/status`. The frontend
  needs it.
- Disabled users (`is_active = 0`):
  - cannot log in;
  - lose their existing sessions immediately;
  - are rejected for HTTP Basic auth.
  Give them the same vague error as a wrong password.

Invariants. Enforce these in the service layer, not only in the UI:

- There must always be at least one active admin.
- An admin cannot delete, disable or demote themselves.
- The last active admin cannot be deleted, disabled or demoted.

## 3. Admin-only user management

Users can only be added by the admin. No public sign-up exists, and none may
be added.

Add an admin router, for example `src/api/users.py`, mounted under
`/api/users`. Every endpoint requires an authenticated admin. A non-admin gets
`403`. An unauthenticated request gets `401`, as the middleware already does.

| Method & path                       | Purpose                                                               |
|-------------------------------------|-----------------------------------------------------------------------|
| `GET /api/users`                    | List users: id, username, is_admin, is_active, created_at, last_login_at, active download count. |
| `POST /api/users`                   | Create user `{username, password, is_admin?}`. Return `201`; return `409` if the user exists. |
| `PATCH /api/users/{id}`             | Change `is_admin` and/or `is_active`, within the invariants in section 2. |
| `POST /api/users/{id}/password`     | Admin resets a user's password and signs out all of that user's sessions. |
| `DELETE /api/users/{id}`            | Delete a user (see below).                                            |

Deleting a user:

1. Cancel the user's active downloads.
2. Delete the user's jobs and files, using the existing job-deletion path. It
   is already safe against path traversal.
3. Delete the user's sessions and the account.
4. Return `204`.

Additional requirements:

- Reuse `validate_username` and `validate_password`. Never return or log
  password hashes or passwords.
- Log `user_created`, `user_deleted`, `user_disabled`, `user_enabled`,
  `user_promoted`, `user_demoted` and `password_reset` with the acting admin's
  username.
- Use Pydantic request and response models. Use the existing `ErrorResponse`
  style.
- Extend `manage_users.py` with:
  - `--admin` on `add`;
  - `promote <user>` and `demote <user>`;
  - `disable <user>` and `enable <user>`;
  - an "admin" column in `list`.
  The CLI is the recovery path when the admin is locked out, so it may bypass
  the "acting admin" checks. It must still enforce "at least one active
  admin".

## 4. Job ownership

- Add a `user_id` column to the `jobs` table: `INTEGER`, nullable, with an
  index.
- Migrate existing rows by assigning them to the first admin.
- Add `user_id` to `DownloadJob`, so it is persisted and loaded with the rest
  of the job. Startup recovery (Phase 3) must keep ownership.
- `POST /api/downloads` records the authenticated user as the owner.
- Scope every downloads endpoint by owner:
  - `GET /api/downloads` returns only the caller's jobs;
  - `GET /api/downloads/{id}`, `/events`, `/file` and `/stream` (if it
    exists) work only on the caller's jobs;
  - `DELETE /api/downloads/{id}` works only on the caller's jobs.
- Accessing another user's job returns `404`, not `403`. Do not reveal that
  the job exists.
- Admins:
  - see only their own jobs by default;
  - can use `GET /api/downloads?all=true` to see everyone's jobs, with an
    `owner` username field;
  - may cancel any user's active download;
  - may remove any user's video through `DELETE /api/downloads/{id}`. This
    deletes the job and its file from disk, using the existing safe deletion
    path.
  A non-admin who passes `all=true` gets `403`.
- An admin removing another user's video:
  - is logged as `job_deleted_by_admin`, with the acting admin, the owner's
    username and the job ID;
  - frees a slot in the owner's per-user limit when the job was active;
  - makes the job disappear from the owner's list. An open SSE stream for that
    job ends cleanly, the same as for a cancelled job.
- Enforce ownership in one place: a dependency or manager method that takes
  the current user. Do not duplicate it ad hoc in each handler.
- When `AUTH_ENABLED=false`, every request acts as one implicit local admin
  identity. Its jobs keep `user_id = NULL` or a sentinel, and the app keeps
  working exactly as it did before this phase. Document this choice.
- Health information and the header's active-download count must not leak
  other users' job details to non-admins. Aggregate counts are fine.

## 5. Per-user active-download limit

- Add a new setting, `MAX_ACTIVE_DOWNLOADS_PER_USER`. The default is `5`, the
  minimum is `1`, and it is validated with `parse_int` like the other
  settings.
- "Active" means status `pending` or `downloading`. Completed, failed and
  cancelled jobs do not count. A user may keep any number of finished videos.
- Creating a job beyond the limit:
  - is rejected with HTTP `429`;
  - returns a clear message, for example
    `"You already have 5 active downloads. Wait for one to finish or cancel one."`;
  - does not create a job.
- The check and the job insert must be atomic under the download manager's
  existing lock. Concurrent requests from the same user must never exceed the
  limit.
- The existing global `MAX_QUEUED_DOWNLOADS` and `MAX_CONCURRENT_DOWNLOADS`
  limits stay. The per-user limit is an additional check.
- Admins are subject to the same limit.
- Expose the caller's limit and current active count to the frontend, for
  example in `/api/auth/status` or a field on the downloads list response.

## 6. Frontend

Keep the existing vanilla HTML, CSS and JavaScript stack and visual style.
Do not add frameworks or build tools.

- Header:
  - show the signed-in username;
  - show an "Admin" badge for admins;
  - keep the logout action.
- URL submission:
  - show "N / 5 active" next to the download button;
  - disable submission at the limit, with an explanatory hint;
  - handle a `429` from the server gracefully, because the limit can also be
    reached from another tab.
- Add an admin-only "Users" panel or page. It can be a section of the
  dashboard or `/users`. It must:
  - list users with role, status, last login and active downloads;
  - provide a create-user form (username, password, confirm password, admin
    checkbox);
  - provide actions to promote/demote, enable/disable, reset password and
    delete. Delete must have a confirmation that states the user's downloads
    will be removed;
  - show server errors inline, for example last-admin violations or duplicate
    usernames.
- Hide the Users panel and admin controls from non-admins. The server-side
  `403` is the real protection.
- Admin "All users' downloads" toggle. When it is enabled:
  - show the owner on each card;
  - show cancel and delete actions on other users' downloads too;
  - the delete confirmation names the owner, for example
    `"Delete alice's video 'Title'? This removes the file permanently."`.
- Keep API calls in `api.js`, as in Phase 2.
- After a `401` (for example, the session was revoked by an admin), redirect to
  the login page.
- The interface must keep working on mobile.

## 7. Security

- Every new endpoint must go through the existing auth middleware. Do not add
  any new path to `PUBLIC_PATHS`.
- Enforce authorization on the server for every admin action and every job
  access. Never rely on hidden UI.
- Disabling a user, deleting a user, a password reset by the admin, and a
  self-service password change must invalidate the affected sessions as
  specified.
- State-changing admin endpoints must keep working with the existing cookie
  settings (SameSite, HttpOnly, `COOKIE_SECURE`). Do not weaken CORS or cookie
  settings.
- Files must remain served only through job IDs the caller owns. A guessed job
  ID from another user returns `404`.
- Throttling still applies to login. It does not need to apply to admin
  endpoints.

## 8. Configuration

| Variable                        | Default | Description                                   |
|---------------------------------|---------|-----------------------------------------------|
| `MAX_ACTIVE_DOWNLOADS_PER_USER` | `5`     | Maximum pending + downloading jobs per user.  |

- Add it to `src/core/config.py`, `docker-compose.yml` (commented or with its
  default) and `README.md`.
- All existing variables keep their meaning.

## 9. Testing

Add tests in the existing `tests/` layout: pytest for the backend, and the
`.mjs` tests for the frontend. Tests must not access the network or YouTube.
Use the existing mocked downloader and temporary databases.

Cover at least:

- The schema migration:
  - an old database without `is_admin`, `is_active` or `user_id` upgrades in
    place;
  - existing jobs and users are kept;
  - the correct user is promoted to admin;
  - the migration is idempotent: running it twice changes nothing.
- Bootstrap and setup create admins.
- Disabled users cannot log in, through either the cookie or Basic auth.
- Admin invariants: an admin cannot delete, disable or demote themselves, and
  the last admin cannot be removed.
- Every `/api/users` endpoint:
  - succeeds for an admin;
  - returns `403` for a regular user;
  - returns `401` when unauthenticated.
- Job ownership:
  - user A cannot list, get, stream, download, subscribe to or delete user B's
    jobs, and gets `404` each time;
  - an admin can, with `?all=true`;
  - a non-admin using `?all=true` gets `403`.
- Admin removal of another user's video:
  - the admin can cancel or delete it;
  - the file is removed from disk;
  - the job disappears from the owner's list;
  - removing an active job frees one of the owner's limit slots;
  - the action is logged.
- Per-user limit:
  - the sixth active job returns `429`;
  - finished jobs do not count;
  - cancelling a job frees a slot;
  - one user's jobs do not consume another user's quota;
  - a concurrent-submission test never exceeds the limit;
  - the setting is configurable.
- Deleting a user cancels their active jobs and removes their files and
  sessions.
- `AUTH_ENABLED=false` still behaves as before.
- New `manage_users.py` subcommands.
- Frontend:
  - the admin panel is rendered only for admins;
  - the limit counter and disabled state work;
  - a `429` is handled;
  - a `401` redirects to the login page.
- All tests from Phases 1–3 still pass.

## 10. Documentation

Update `README.md` with:

- The roles, and how the first admin is created: `ADMIN_USERNAME` /
  `ADMIN_PASSWORD`, or first-run setup.
- Managing users through the web UI and through `manage_users.py`, including
  how to recover a locked-out admin.
- Download ownership and visibility rules.
- The per-user active-download limit and how to change it.
- The upgrade note: existing jobs are assigned to the first admin
  automatically.

## 11. Task list (copy into `.ralph/phase4_progress.md`)

    - [ ] T1  Inspect the code listed in section 1 and write the plan in Notes
    - [ ] T2  Users schema: is_admin + is_active columns, idempotent migration, admin promotion + tests
    - [ ] T3  Bootstrap/setup create admins; disabled users rejected (cookie + Basic) + tests
    - [ ] T4  Admin invariants in the service layer (last admin, self-protection) + tests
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

## 12. Definition of done

The phase is complete when all of the following are true:

1. Every user must authenticate with a password. No unauthenticated path
   exposes downloads or user data.
2. Only admins can create, modify or delete users, through the API, the UI or
   the CLI. There is no self-registration once one user exists.
3. There is always at least one active admin.
4. Every job has an owner. Users can see and act only on their own jobs.
   Admins can view everyone's jobs, and can cancel or remove any user's video
   (file included) from the API and the UI.
5. No user can have more than `MAX_ACTIVE_DOWNLOADS_PER_USER` (default 5)
   pending + downloading jobs, even when submitting concurrently.
6. Existing Phase 3 databases upgrade automatically, without losing jobs,
   files or users.
7. `AUTH_ENABLED=false` still works as a single-user mode.
8. The frontend shows the user's identity and download quota, and admins get a
   working Users panel.
9. The README documents roles, user management, ownership and limits.
10. All new and existing tests pass.
11. Every task in `.ralph/phase4_progress.md` is checked, or is `BLOCKED` with
    a reason a human must resolve.

If any task is `BLOCKED`, do **not** output the completion promise. Leave the
reason in Notes and stop.

## Development instructions

- Make small, incremental changes. Do one task per iteration.
- Preserve working features from previous phases.
- Prefer extending the existing repositories, services and middleware over new
  abstractions.
- Do not introduce Redis, Celery, PostgreSQL, JWT libraries, frontend
  frameworks or other new infrastructure.
- Do not leave placeholder implementations.
