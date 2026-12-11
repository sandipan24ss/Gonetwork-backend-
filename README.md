# GoNetwork Backend

The server behind **GoNetwork**, a group-buying network. Buyers post what they need, similar buyers are matched, and they join a group (with its own chat) to buy together at a better price.

- **Language and tools:** Python, FastAPI, Firebase Admin SDK (Auth and Realtime Database)
- **Hosting:** Vercel
- **Size:** three files, `main.py`, `logic.py` and `core.py`
- **Tests:** 107 automated checks in `test_backend.py`, and every flow checked on the live site

---

## Status

| Check | Result |
|---|---|
| Production | Verified |
| Firebase integration | Verified |
| API deployment | Verified |
| Authentication | Verified |
| Multi-user group operations | Verified |
| Automated tests | 107 passed |

---

## 1. The problem this backend solves

If a web page is allowed to write to the database directly, **anyone can cheat**. A person can open the browser tools and:

- post as someone else
- delete other people's posts
- send a million messages
- put fake prices or giant text in the database
- join the same group twice, or take the last seat for free

Checks written inside a web page do not help, because the page is on the user's computer and can be edited.

**So in GoNetwork the pages can only read. Every change goes through this backend.** The backend runs on our server, so nobody can change its rules. It checks every request and only then writes to the database.

---

## 2. How it works (the big picture)

![Backend diagram](backend-diagram.png)

The same picture as text:

```mermaid
flowchart TD
    U[Browser user] -->|uses| P[HTML pages]
    P -->|POST JSON| M[main.py: the front door]
    M --> G[Guard: size, JSON only, speed, headers]
    M --> T[Token check: who are you?]
    M --> L[logic.py: what this action does]
    L --> V[Validation: is the data clean?]
    L --> R[Rate limits: is this too fast?]
    L --> S[Firebase store: save safely]
    T --> A[(Firebase Auth)]
    S --> D[(Realtime Database)]
```

**The three files**

| File | Its job |
|---|---|
| `main.py` | The front door. Lists every route, turns every error into a clear answer, and wraps all requests in the Guard. |
| `logic.py` | The real work, one function per action: posts, profile, interest, messages, group buys, group chat, matching. |
| `core.py` | Shared tools: validation, rate limits, the Firebase connection, the login check and the Guard. |

---

## 3. What happens to one request (step by step)

Take the action "show interest in a post". Every action follows the same path.

1. **Guard** (before any code runs). Is the body smaller than 16 KB? Is it JSON? Is this IP sending too many requests? The Guard also adds security headers to the answer.
2. **Token check.** The page sends the user's Firebase login token. The backend asks Firebase Auth whether it is real, not expired and not revoked. The user's id comes **from the token**, never from the request.
3. **Rate limit.** Has this user done this action too many times recently? If yes, stop with a clear message.
4. **Validation.** Is every field the right type and size? Is the post id a safe id? Unknown extra fields are ignored.
5. **Permission.** Is this user allowed to do this? For example, you can't show interest in your own post.
6. **Save safely.** The change is written to Firebase. Related changes are saved together or not at all.
7. **Answer.** A small JSON answer goes back, or `{"detail": "one clear sentence"}` if something was wrong.

---

## 4. The routes

All routes are `POST`, take JSON, and need `Authorization: Bearer <Firebase login token>`. The only exception is `GET /api/health`.

| Page | Route | What it does |
|---|---|---|
| Post | `/api/post/create` | Create a post |
| | `/api/post/edit` | Edit your own post (details, location, price) |
| | `/api/post/report` | Report a post (one report per person per post) |
| | `/api/post/check-duplicates` | Warn if a very similar post already exists |
| Home | `/api/home/delete-post` | Delete your own post |
| | `/api/home/interest` | Show or remove interest in a post |
| | `/api/home/profile` | Save your profile (only the fields you send change) |
| Messages | `/api/messages/send` | Send a one-to-one message |
| | `/api/messages/read` | Mark a chat as read |
| Group Buys | `/api/group-buys/matches` | Find similar buyers, with average price and top places |
| | `/api/group-buys/create` | Start a group buy |
| | `/api/group-buys/join` | Join a group |
| | `/api/group-buys/leave` | Leave a group |
| | `/api/group-buys/close` | Close your own group |
| | `/api/group-buys/chat/send` | Send a message in a group's chat (members only) |
| Check | `GET /api/health` | Shows `{"status":"ok"}` |

---

## 5. What it does in each situation

| Situation | What the backend does | Answer |
|---|---|---|
| A normal user posts a product | Checks, saves, returns the new post | 200 |
| Someone sends a fake or expired login token | Refuses before doing anything | 401 "Please log in again" |
| A logged-out or disabled account tries to act | Refuses (revoked tokens are checked) | 401 or 403 |
| Someone tries to delete or edit **another person's** post | Compares the owner with the token's user | 403 "You can only delete your own posts" |
| Someone posts 6 times in 10 minutes | Counts in the database and stops them | 429 "Too many requests. Please wait N seconds" |
| A price like `-5`, `abc`, `1e308` or `NaN` | Rejects bad numbers | 400 "Target price must be a number" |
| A message with hidden text-direction tricks or control characters | Removes the invisible characters, then checks the length | cleaned text, or 400 if empty |
| A post id like `../users` or `a/b` | Rejects ids that are not plain letters, digits, `-` and `_` | 400 "Post is not valid" |
| A request body bigger than 16 KB | The Guard refuses, even for chunked uploads | 413 |
| A request that is not JSON | The Guard refuses | 415 |
| One IP sends too many requests | The Guard slows it down | 429 |
| Two people tap the **last seat** of a group at the same moment | A database transaction lets exactly one win | 200 for one, 409 "This group buy is full" for the other |
| The same person taps Join twice | An atomic claim allows only one seat | 409 "You have already joined" |
| Someone who did not join tries to chat in a group | Checks the member list on the server | 403 "Join this group to chat" |
| A group is closed or past its deadline | Joining is refused. A closed group's chat is read-only | 409 |
| Someone sends a message "about a product" that is not the recipient's post | Ignores the product tag | message sent without the tag |
| The database or Google is down | Logs the real error, shows a friendly message | 503 "Service is busy" |
| The Firebase key is missing or wrong | Logs it, never shows setup details | 503 "The server is not set up correctly yet" |
| An unexpected bug | The Guard catches it, logs it with a reference id | 500 "Something went wrong (ref abc123)" |

The user **never** sees a stack trace, a secret or an internal path. The reference id lets us find the real error in the server log.

---

## 6. Examples

### Example 1: Priya posts what she wants to buy

The page sends:

```json
POST /api/post/create
Authorization: Bearer <her login token>

{ "category": "Electronics", "product": "iPhone 16", "location": "Siliguri, West Bengal",
  "price": "95,000", "details": "Need 10 phones for our office team.",
  "uid": "someone-else", "type": "Dealer" }
```

The backend:

1. Verifies her token, so her id is `Xy12...` (taken from the token).
2. Counts the request against her limits.
3. Cleans and checks every field. The price becomes `95000`, and the extra `uid` and `type` are **ignored**.
4. Saves the post with `uid` = her real id, `type` = `Buyer`, the price shown as `₹95,000`, and the time set by the server.

It answers `200` with the saved post. The attacker's tricks (`uid`, `type`) changed nothing.

### Example 2: A cheater tries to delete Rahul's post

```json
POST /api/home/delete-post   { "id": "-abc123" }
```

The backend finds the post, sees that its owner is Rahul, and sees that the token belongs to someone else. It answers `403 "You can only delete your own posts."` and nothing is deleted.

### Example 3: The last seat in a group

A group needs at most 5 people and 4 have joined. Asha and Ravi tap **Join** at the same moment.

- The backend first claims a membership slot for each person, atomically.
- Then it tries to add 1 to the member count inside a database transaction. The transaction checks the maximum.
- One of them gets the seat. The other gets `409 "This group buy is full"` and their claim is removed, so they are not left half-joined.

### Example 4: Group chat

1. Priya joins the group. Her name is stored with her membership.
2. She sends a message. The backend checks she is a member, cleans the text, limits her speed, and saves it with her name.
3. The page reads the chat live from Firebase. The database rules let **only members** read it.
4. Priya leaves. She is removed from the member list, so she can no longer read or send.

### Example 5: Someone floods the server

A script posts every second. The first 5 posts in 10 minutes work. The 6th gets `429 "Too many requests. Please wait 540 seconds"`. The counters live in the database, so this works even when Vercel runs many copies of the server.

---

## 7. How it rechecks everything (layers of safety)

Each layer protects even if another one fails.

1. **The pages** check the form for quick feedback. This is only a convenience.
2. **The Guard** limits size, type and speed for every request.
3. **The login check** proves who is calling on every request. It also rejects revoked and disabled accounts.
4. **Validation** checks type, length, allowed values, number ranges, phone format and safe ids. It removes invisible and text-direction characters. It uses full matches, so tricks like a trailing newline do not pass.
5. **Rate limits** are per user, per action, and also per recipient for messages. Several time windows apply (per minute and per day). Bad requests count too.
6. **Permission checks** make sure only owners can edit, delete or close, and only members can chat.
7. **Atomic saves.** Transactions are used for seats, interests and rate counters. Multi-part writes are all-or-nothing.
8. **Database rules** are the last wall. Browsers can only read, and every `.write` is `false`. Only this backend, with the Admin key, can write.
9. **Safe paths.** Every database path is checked to be plain letters, digits, `-`, `_` and `/` before use.
10. **Safe errors.** Expected problems get a clear sentence. Unexpected ones are logged, and the user sees only a generic message.
11. **Tests.** 107 automated checks cover normal use and attacks (bad ids, bad prices, stealing, spam, races, huge bodies, crashes).

### Error codes

| Code | Meaning |
|---|---|
| 200 | Done |
| 400 | The data is not valid |
| 401 | Not logged in, or login expired |
| 403 | Logged in, but not allowed |
| 404 | The post, group or user does not exist |
| 409 | Not possible right now (group full, closed, already joined) |
| 413 / 415 | Body too big / not JSON |
| 429 | Too many requests |
| 500 | Our bug (logged with a reference id) |
| 503 | Database or Google is busy, or the server is not set up |

---

## 8. Limits we enforce

| Rule | Limit |
|---|---|
| Request body | 16 KB, JSON only |
| Product name / Location | 2 to 80 characters |
| Post details / Group details | 10 to 1000 characters |
| Message (chat or group chat) | up to 1000 characters |
| Price | 1 to 100,000,000 (whole rupees) |
| Phone | 7 to 15 digits |
| Group size | 2 to 1000 people, open 1 to 90 days |

| Action | Rate limit per user |
|---|---|
| Any request | 240 per minute |
| Create post | 5 per 10 minutes, 30 per day |
| Edit or close | 30 per hour |
| Delete post | 30 per hour |
| Show interest | 60 per minute |
| Save profile | 20 per hour |
| Send message | 40 per minute, 600 per day |
| Messages to one person | 15 per minute |
| Group chat message | 40 per minute, 600 per day |
| Start a group | 5 per hour, 20 per day |
| Join or leave a group | 30 per hour |
| Report a post | 10 per hour |
| Find matches | 30 per minute |

Each IP address is also limited to 240 requests per minute (best effort).

---

## 9. How matching works

When you ask for similar buyers, every recent post gets a score from 0 to 1:

- **60%** product name similarity (shared words and spelling closeness)
- **25%** location (same city counts fully, same state counts half)
- **15%** price closeness

A post needs a name similarity of at least 0.5 and a total score of at least 0.55 to count as a match. The answer also contains the group size, the average and median target price and the top locations. The duplicate check uses a stricter limit (0.8) so it only warns about near-identical posts.

---

## 10. What is stored (Firebase Realtime Database)

| Path | What | Who can read it |
|---|---|---|
| `posts/{id}` | Buyer posts | everyone |
| `users/{uid}` | Profile | only that user |
| `chats/{chatId}/messages` | One-to-one messages | only the two people |
| `userChats/{uid}` | Your inbox | only you |
| `groupBuys/{id}` | Group buys | everyone |
| `groupMembers/{id}/{uid}` | Who joined (with name) | members of that group |
| `groupChats/{id}/messages` | Group chat | members of that group |
| `rateLimits/{uid}` | Speed counters | nobody (backend only) |
| `moderationReports` | Reported posts | nobody (backend only) |

**Nobody can write from a browser.** The rules file is `firebase-database.rules.json`.

---

## 11. Why this is better than a page-only app

| Page talks to the database directly | GoNetwork with this backend |
|---|---|
| Checks can be edited away in the browser | Checks run on our server |
| Anyone can write any data | Only clean, checked data is saved |
| One user can pretend to be another | The user id comes from a verified token |
| No limit on spam | Rate limits per user, per person and per IP |
| Two people can take the last seat | Transactions allow only one |
| Secrets would sit in the page | The Firebase Admin key stays on the server |
| Errors can show internal details | Clear sentences, details only in the log |
| Hard to test | 107 automated tests, plus live testing of every flow |

---

## 12. Setup

**Environment variables (Vercel, or a local `.env`):**

| Name | Meaning |
|---|---|
| `FIREBASE_SERVICE_ACCOUNT` | The whole contents of the Firebase service account key (required) |
| `ALLOWED_ORIGINS` | The frontend address, only needed if the pages live on another address. No `/` at the end. |
| `CHECK_REVOKED` | `1` (default) rejects logged-out users at once. `0` is a little faster. |
| `FIREBASE_DATABASE_URL` | Only if you change the database |

**Never** put the service account key in the pages or on GitHub.

**Run locally**

```
pip install -r requirements.txt
export FIREBASE_SERVICE_ACCOUNT_FILE=./serviceAccount.json
uvicorn main:app --reload
python -m pytest -q
```

**Deploy**

1. Push to GitHub with `main.py`, `logic.py`, `core.py`, `requirements.txt` and `vercel.json` at the top level.
2. Import the repo in Vercel and add `FIREBASE_SERVICE_ACCOUNT` (and `ALLOWED_ORIGINS` if needed).
3. Set the function region to Singapore (`sin1`), close to the database, for faster answers.
4. Open `/api/health`. It should show `{"status":"ok"}`.
5. Paste `firebase-database.rules.json` into Firebase, but only after the backend works.
6. Restrict the Firebase web API key to your site in Google Cloud.

---

## 13. Known Limits and Verification Status

- **Production verification:** Live Firebase integration, deployed API endpoints, authentication, messaging, group-buying operations and multi-user workflows have been manually verified.
- **Automated testing:** 107 automated checks cover normal operations, security controls, invalid inputs and concurrency scenarios.
- **Interested-user privacy:** Interested-user IDs are currently stored inside public posts. Moving them to a private database path remains a planned improvement.
- **IP rate limiting:** The per-IP limit is best-effort and maintained in memory per server instance. Database-backed per-user limits provide the primary protection.
- **Cold starts:** The first request after an idle period may take longer due to Vercel cold starts.
- **Dealer registration:** Dedicated dealer registration routes are not implemented yet.

---

## 14. Added: dealers, product images and the admin dashboard

Everything above still describes the system exactly as it was. This section covers what was
**added on top** of it. No existing route, database path or rule changed, and the original
101 automated checks still pass untouched.

### 14.1 The four moving parts

| Part | Where | What it does |
|---|---|---|
| Dealer applications | `dealer.py` + `/api/dealer/...` | A user applies with business details and a proof link. State is `pending` → `approved` or `rejected`, plus `withdrawn`. |
| Images | `dealer.py` + `/api/images/...` | The browser posts the picture **to this API**; the server checks it and forwards it to ImgBB with a key that never leaves the server. Only pictures that user uploaded can be attached to their posts. |
| Admin dashboard | `dealer.py` + `/api/admin/...` | Counts, applications, approve/reject, reported content, post removal, account disabling. Every route requires the admin custom claim. |
| Verified badge | `logic.create_post` | `type` and `verified` on a post come from the dealer row in the database, never from the request body. |

### 14.2 Why the admin login is two steps

1. The admin logs in with a normal Firebase account.
2. They send `ADMIN_EMAIL` + `ADMIN_PASSWORD` to `/api/admin/login`. Only a real match, on the
   admin's own account, makes the server call `set_custom_user_claims(uid, {"admin": true})`.

From then on every admin route is authorised by **Firebase itself** through the claim on the
verified token - the page never decides anything. `/api/admin/logout` removes the claim again.
The password is compared with `hmac.compare_digest`, the same answer is returned whether the
email or the password was wrong, and both attempts and refusals are written to `adminAudit/`.

### 14.3 How a picture is uploaded (through this backend)

The browser never talks to ImgBB. One route does the whole job:

1. `POST /api/images/upload` with the **raw picture bytes** and `Content-Type: image/*`.
2. The **Guard** allows this one path a 6 MB body (every other route stays JSON-only, 16 KB),
   and still counts the request against the per-IP limit.
3. `verify_token` proves who is calling; `core.hit(..., "upload")` throttles 30/hour, 120/day.
4. `dealer.sniff_image()` decides the real type from the bytes (JPEG/PNG/GIF/WebP magic numbers),
   **not** from the header, and refuses anything else.
5. `dealer._post_to_imgbb()` forwards the picture over HTTPS with `IMGBB_API_KEY`, with a 15 second
   timeout. HTTP errors, timeouts and odd answers all become one clear sentence.
6. The returned link must be on `i.ibb.co` / `ibb.co`; it is stored in `uploads/{uid}` and returned
   as `{"url": ...}`.

`create_post` / `edit_post` accept a picture only if it is in that user's `uploads/` list, so a link
from anywhere else, another user's link, or an `http://` link is refused. `POST /api/images/rules`
tells the picker the size/type/count limits — no endpoint, no key.

### 14.4 New database paths (nothing existing moved)

| Path | What | Who can read it |
|---|---|---|
| `dealers/{uid}` | application + `status`, `verified`, `proof`, `note` | the user (own row) and the backend |
| `uploads/{uid}/{hash}` | image links this user uploaded | the backend |
| `adminAudit/{id}` | admin logins, dealer decisions | the backend |
| `adminLog/{id}` | account disabling | the backend |
| `moderationLog/{id}` | posts removed by an admin | the backend |
| `posts/{id}/images` | up to 6 picture links (optional) | everyone (same as the post) |
| `posts/{id}/verified` | `true` only for approved dealers | everyone |
| `users/{uid}/role` | `buyer` or `dealer` (display only) | the user and the backend |

The rules file needs the same read-only stance as before: browsers read, only this backend writes.
`dealers/`, `uploads/`, `adminAudit/` and `adminLog/` should be unreadable to other users
(`.read: "$uid === auth.uid"`, or `false`).

### 14.5 New environment variables

| Name | Meaning |
|---|---|
| `IMGBB_API_KEY` | ImgBB upload key, used only by the server. Without it `/api/images/upload` and `/api/images/rules` report that uploads are not set up. |
| `ADMIN_EMAIL` | The one address allowed to unlock the dashboard. |
| `ADMIN_PASSWORD` | Checked on the server on every unlock. Never stored, logged or returned. |

Set them in Vercel (Settings → Environment Variables), never in the repository. If `ADMIN_EMAIL`
or `ADMIN_PASSWORD` is missing, `/api/admin/login` answers **503 "The admin login is not set up
yet."** - it never falls back to a default password.

### 14.6 New limits

| Action | Rate limit per user |
|---|---|
| Apply as a dealer | 3 per hour, 6 per day |
| Picture upload | 30 per hour, 120 per day |
| Everything else | unchanged |

Product pictures: 6 per post, 5 MB each, JPG/PNG/WebP/GIF only.

### 14.7 What the added tests cover

`test_features.py` adds **55 checks** to the original 101:

* a browser cannot forge the dealer type, the badge or the admin claim
* pending / rejected / withdrawn dealers are blocked with the right sentence
* an image link you did not upload is refused, and a refused post writes nothing
* admin login: wrong password, wrong account, unconfigured server, and success that sets the claim
* every admin route refuses a normal user
* approve sets `verified` everywhere; reject records the note and clears it
* post removal and account disabling are logged
* no new route returns `ADMIN_PASSWORD`, `ADMIN_EMAIL` or the image key
* the upload route works **end to end through the real FastAPI app**: a real picture is accepted,
  a fake one is refused with 400, JSON on that path gets 415, an oversized JSON body still gets 413,
  and the key appears in no response
* an upload without a login gets 401
* all 11 admin routes answer 403 for a normal user **before** their handler runs
* dashboard reads stay bounded (no whole-table download)

---

## 15. Setup for the added features (3 minutes)

1. **ImgBB** - create a free account, copy the API key from <https://api.imgbb.com/>, add it as
   `IMGBB_API_KEY` in Vercel.
2. **Admin account** - create the admin's Firebase account (any address you control), add
   `ADMIN_EMAIL` and `ADMIN_PASSWORD` in Vercel. Open `/admin.html`, sign in with that account,
   then enter the admin password once.
3. **Rules** - keep every `.write` false. Make `dealers/{uid}` readable only by that user.
4. Redeploy, then check `GET /api/health` still answers `{"status":"ok"}`.
