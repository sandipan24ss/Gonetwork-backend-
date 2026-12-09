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

from fastapi import Body, Depends, FastAPI, Header
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as HTTPError

import core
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
}
for path, fn in ROUTES.items():
    app.add_api_route(path, _endpoint(fn), methods=["POST"])


@app.get("/api/health")
def health():
    return {"status": "ok"}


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
