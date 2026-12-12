"""main.py - the front door (file 3 of 3). Every request from every page arrives here.

  1. Guard (core.py) wraps everything: size limit, JSON only, throttling, security headers.
  2. The login token is checked once per request (auth_user dependency).
  3. The request goes to the function in logic.py for that page:
       /api/post/...             post.html (create, edit, report, check-duplicates)
       /api/home/...             home.html
       /api/messages/...         messages.html
       /api/group-buys/...       group buys page (matches, create, join, leave, close)
Run locally:  uvicorn main:app --reload
"""
import os

from fastapi import Body, Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as HTTPError

import core
import dealer
import logic

# No docs/openapi pages: they would show attackers every route.
app = FastAPI(title="GoNetwork API", docs_url=None, redoc_url=None, openapi_url=None)

# Same-origin by default (pages and API share one Vercel address), so no CORS at all.
# Only if the pages live on another address, list it in ALLOWED_ORIGINS.
origins = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip() and o.strip() != "*"]
if origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["POST"],
        allow_headers=["Authorization", "Content-Type"],
        max_age=600,
    )
app.add_middleware(core.Guard)  # added last = outermost


def auth_user(authorization: str = Header(default=None)):
    return core.verify_token(authorization)


def _endpoint(fn):
    def endpoint(data: dict = Body(...), user: dict = Depends(auth_user)):
        return fn(core.get_store(), user, data)

    return endpoint


def _admin_endpoint(fn):
    """Every admin route goes through here, so the claim is checked once, before any handler
    code runs. A new admin route cannot forget the check: it simply would not be admin-only."""

    def endpoint(data: dict = Body(...), user: dict = Depends(auth_user)):
        dealer.require_admin(user)
        return fn(core.get_store(), user, data)

    return endpoint


ROUTES = {
    "/api/post/create": logic.create_post,
    "/api/home/delete-post": logic.delete_post,
    "/api/home/interest": logic.toggle_interest,
    "/api/home/profile": logic.save_profile,
    "/api/messages/send": logic.send_message,
    "/api/messages/read": logic.mark_read,
    "/api/post/edit": logic.edit_post,
    "/api/post/report": logic.report_post,
    "/api/post/check-duplicates": logic.check_duplicates,
    "/api/group-buys/matches": logic.find_matches,
    "/api/group-buys/create": logic.create_group,
    "/api/group-buys/join": logic.join_group,
    "/api/group-buys/leave": logic.leave_group,
    "/api/group-buys/close": logic.close_group,
    "/api/group-buys/chat/send": logic.send_group_message,
    # ---- added: dealer system, images, admin dashboard (new routes only, nothing renamed) ----
    "/api/dealer/apply": dealer.apply_dealer,
    "/api/dealer/withdraw": dealer.withdraw_application,
    "/api/dealer/me": dealer.my_dealer,
    "/api/images/rules": dealer.image_upload_rules,
    "/api/images/confirm": dealer.confirm_upload,
    "/api/post/images": dealer.attach_images,
    "/api/admin/login": dealer.admin_login,
    "/api/admin/logout": dealer.admin_logout,
    "/api/admin/stats": dealer.admin_stats,
    "/api/admin/applications": dealer.admin_applications,
    "/api/admin/dealer": dealer.admin_decide_dealer,
    "/api/admin/posts": dealer.admin_posts,
    "/api/admin/delete-post": dealer.admin_delete_post,
    "/api/admin/users": dealer.admin_users,
    "/api/admin/delete-user": dealer.admin_delete_user,
    "/api/admin/reports": dealer.admin_reports,
    "/api/admin/close-report": dealer.admin_close_report,
    # one-off maintenance: fill the membership index from the existing memberships
    "/api/admin/rebuild-group-index": dealer.admin_rebuild_group_index,
}
for path, fn in ROUTES.items():
    endpoint = _admin_endpoint(fn) if path.startswith("/api/admin/") else _endpoint(fn)
    app.add_api_route(path, endpoint, methods=["POST"])


# Pictures are the one route that takes a file instead of JSON, because they are proxied
# through this API (the ImgBB key never leaves the server). Everything below still applies:
# the Guard caps the body, the login is checked first, and the bytes are sniffed in dealer.py.


async def auth_user_file(authorization: str = Header(default=None)):
    return core.verify_token(authorization)


@app.post("/api/images/upload")
async def image_upload(request: Request, user: dict = Depends(auth_user_file)):
    """The picture arrives as raw bytes (Content-Type: image/*), not as JSON or multipart."""
    body = await request.body()
    return dealer.image_upload(core.get_store(), user, body)


@app.get("/api/health")
def health():
    # The health check is a read-only status line with no user data, so it may be cached at the
    # edge for a few seconds. That absorbs polling and, because the shared cache keeps hitting
    # the function, it also keeps the instance warm for the first real action after an idle gap.
    return JSONResponse(
        {"status": "ok"},
        headers={"Cache-Control": "public, max-age=0, s-maxage=30, stale-while-revalidate=60"},
    )


# ---- every error becomes clean JSON: {"detail": "one clear sentence"} ----


@app.exception_handler(core.ApiError)
async def api_error(request, exc):
    return JSONResponse({"detail": exc.message}, status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def bad_request(request, exc):
    return JSONResponse({"detail": "Invalid request."}, status_code=400)


@app.exception_handler(HTTPError)
async def http_error(request, exc):
    messages = {404: "Not found.", 405: "Method not allowed.", 413: "Request is too large."}
    return JSONResponse({"detail": messages.get(exc.status_code, "Invalid request.")}, status_code=exc.status_code)


# Unexpected crashes are caught by Guard: logged with a reference id, user sees a generic message.

# Local development only: also serve the HTML pages so pages and API share one address.
# (On Vercel the public/ folder is served by Vercel itself.)
if not os.environ.get("VERCEL"):
    app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(os.path.abspath(__file__)), "public"), html=True), name="site")
