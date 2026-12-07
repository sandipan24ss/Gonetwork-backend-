# GoNetwork

HTML pages + Python (FastAPI) backend + Firebase Admin SDK, deployed GitHub -> Vercel.

```
public/        index.html, home.html, post.html, messages.html
main.py        front door: routes, error handlers, security guard on every request
logic.py       what each page's request does (posts, profile, messages, group buys, matching)
core.py        validation, rate limits, Firebase Admin connection, login-token check, Guard middleware
test_backend.py   pytest (101 checks, no Firebase needed)
firebase-database.rules.json   browsers can only READ; only this backend writes
vercel.json    security headers for the pages
```

## API (all POST, JSON, `Authorization: Bearer <Firebase ID token>`)
| Page | Route |
|---|---|
| post | `/api/post/create`, `/edit`, `/report`, `/check-duplicates` |
| home | `/api/home/delete-post`, `/interest`, `/profile` |
| messages | `/api/messages/send`, `/read` |
| group buys | `/api/group-buys/matches`, `/create`, `/join`, `/leave`, `/close` |
| any | `GET /api/health` |

Errors are always `{"detail": "one clear sentence"}`.

## Security built in
- Login token verified with Firebase Admin on every call (`check_revoked`), exact header parsing.
- Every field validated: types, lengths, allowed categories, price format, phone, ids (`fullmatch`), invisible/bidi characters removed. Server sets `uid`, `type`, `created`; extra fields are ignored.
- Ownership checks (delete/edit/close); product tag only from the recipient's own post.
- Rate limits per user (several windows, per message recipient) stored in the database, so they work on serverless; plus a best-effort per-IP throttle.
- Guard: 16 KB body limit (also for chunked bodies), JSON only, security headers, crashes become a generic error with a reference id (details only in the log).
- Atomic writes: transactions for seats/interests, all-or-nothing multi-path updates.
- No docs/openapi pages, no CORS by default, DB paths whitelisted, Firebase errors -> 503.

## Run locally
```
pip install -r requirements.txt
export FIREBASE_SERVICE_ACCOUNT_FILE=./serviceAccount.json
uvicorn main:app --reload      # http://localhost:8000  (pages + API on one address)
python -m pytest -q
```

## Deploy
1. Push to GitHub (`serviceAccount.json` is git-ignored).
2. Vercel -> New Project -> import. Add env var `FIREBASE_SERVICE_ACCOUNT` (whole JSON).
3. Firebase console: Auth -> Email/Password ON; Authorized domains -> add your `*.vercel.app`.
4. Open `/api/health` -> `{"status":"ok"}`. Only then publish `firebase-database.rules.json` (old pages wrote directly).
5. Google Cloud console -> Credentials -> restrict the Firebase **web API key** to your site (HTTP referrers). Consider Firebase App Check.
6. `vercel.json` ships the CSP as *Report-Only*; after checking the browser console shows no violations, rename the key to `Content-Security-Policy`.

## Not verified
Tested with a fake database and direct ASGI calls. Not run against real Firebase, FastAPI or Vercel in the build environment: do a smoke test (sign up, post, message, join a group) after deploying.
