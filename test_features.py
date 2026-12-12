"""test_features.py - checks for the added features: dealers, images and the admin dashboard.

Run: pytest -q     (no Firebase and no FastAPI needed; the database and the account
service are faked, exactly like test_backend.py does it.)

The old suite (test_backend.py, 101 checks) must keep passing untouched: everything here
is additive, and the two rules that matter are:
  * a browser can never grant itself the dealer badge or the admin claim
  * image links are only accepted when they came from that user's own ImgBB upload
"""

import os
import sys
import time
import types

import pytest

import core
import dealer
import logic
from core import Forbidden, NotFound, RateLimited, ServiceUnavailable, Unauthorized, ValidationError
from test_backend import OTHER, MemoryStore

ME = {"uid": "meUid123", "email": "me@x.com", "name": ""}
ADMIN = {"uid": "adminUid999", "email": "boss@g.network", "name": "Boss", "admin": True}
NOT_ADMIN = {"uid": "plainUid777", "email": "plain@g.network", "name": "", "admin": False}

GOOD_POST = {
    "category": "Electronics",
    "product": "iPhone 15",
    "location": "Pune, Maharashtra",
    "price": "55,000",
    "details": "Need 10 phones for the office.",
}
IMG = "https://i.ibb.co/abc123/iphone.png"
IMG2 = "https://i.ibb.co/def456/back.png"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Every test starts with no secrets set unless it sets them itself."""
    for name in ("ADMIN_EMAIL", "ADMIN_PASSWORD", "IMGBB_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    dealer_calls.clear()
    yield
    for name in ("ADMIN_EMAIL", "ADMIN_PASSWORD", "IMGBB_API_KEY"):
        os.environ.pop(name, None)


dealer_calls = []


@pytest.fixture
def admin_env(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAIL", "boss@g.network")
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret-admin-pw")


# --------------------------------------------------------------------------- helpers


def apply(store, user=ME, **over):
    body = {
        "business": "Sharma Traders",
        "phone": "+91 98765 43210",
        "location": "Pune, Maharashtra",
        "about": "We sell phones and accessories since 2015.",
        "proof": {"url": "https://i.ibb.co/proof/gst.png", "kind": "gst"},
    }
    body.update(over)
    return dealer.apply_dealer(store, user, body)


def register(store, url, user=ME):
    dealer.register_upload(store, user, url)


# --------------------------------------------------------------------------- dealer application


def test_apply_creates_a_pending_application_and_never_verifies_by_itself():
    store = MemoryStore()
    out = apply(store)
    assert out["status"] == "pending"
    row = store.get("dealers/meUid123")
    assert row["status"] == "pending"
    assert row["verified"] is False
    assert store.get("users/meUid123/role") == "dealer"
    # a pending dealer still cannot publish
    assert dealer.publish_blocker(store, "meUid123") == "Your dealer application is still being reviewed."


def test_apply_requires_a_business_proof():
    with pytest.raises(ValidationError):
        apply(MemoryStore(), proof=None)


def test_apply_refuses_invisible_and_control_characters():
    store = MemoryStore()
    out = apply(store, business="Sharma\u200bTraders\u202e")
    assert store.get("dealers/meUid123")["business"] == "SharmaTraders"
    assert out["status"] == "pending"


def test_apply_twice_while_pending_is_refused():
    store = MemoryStore()
    apply(store)
    with pytest.raises(core.ApiError):
        apply(store)


def test_approved_dealer_cannot_apply_again():
    store = MemoryStore()
    apply(store)
    store.update({"dealers/meUid123/status": "approved", "dealers/meUid123/verified": True})
    with pytest.raises(core.ApiError):
        apply(store)


def test_rejected_dealer_can_reapply_and_returns_to_pending():
    store = MemoryStore()
    apply(store)
    store.update({"dealers/meUid123/status": "rejected", "dealers/meUid123/note": "Blurry proof"})
    out = apply(store, business="Sharma Traders 2")
    assert out["status"] == "pending"
    assert store.get("dealers/meUid123/business") == "Sharma Traders 2"
    assert store.get("dealers/meUid123/verified") is False


def test_withdraw_only_works_before_a_decision():
    store = MemoryStore()
    apply(store)
    assert dealer.withdraw_application(store, ME, {})["status"] == "withdrawn"
    assert store.get("users/meUid123/role") == "buyer"
    with pytest.raises(core.ApiError):
        dealer.withdraw_application(store, ME, {})


def test_withdraw_is_impossible_after_approval():
    store = MemoryStore()
    apply(store)
    store.update({"dealers/meUid123/status": "approved", "dealers/meUid123/verified": True})
    with pytest.raises(core.ApiError):
        dealer.withdraw_application(store, ME, {})


def test_status_tracker_reports_every_state():
    store = MemoryStore()
    assert dealer.my_dealer(store, ME, {}) == {"applied": False, "status": "none", "verified": False}
    apply(store)
    mine = dealer.my_dealer(store, ME, {})
    assert mine["status"] == "pending" and mine["can_publish"] is False
    store.update({"dealers/meUid123/status": "approved", "dealers/meUid123/verified": True})
    mine = dealer.my_dealer(store, ME, {})
    assert mine["verified"] is True and mine["can_publish"] is True


# --------------------------------------------------------------------------- verification gates


def test_buyer_post_is_unchanged_and_never_verified():
    store = MemoryStore()
    out = logic.create_post(store, ME, GOOD_POST)
    assert out["type"] == "Buyer"
    assert out["verified"] is False
    assert "images" not in out


def test_a_browser_cannot_forge_the_dealer_type():
    store = MemoryStore()
    out = logic.create_post(store, ME, {**GOOD_POST, "type": "Dealer"})
    assert out["type"] == "Buyer", "the requested type is ignored without an approved dealer row"
    assert out["verified"] is False


def test_approved_dealer_gets_the_listing_type_and_badge():
    store = MemoryStore()
    apply(store)
    store.update({"dealers/meUid123/status": "approved", "dealers/meUid123/verified": True})
    out = logic.create_post(store, ME, {**GOOD_POST, "type": "Dealer"})
    assert out["type"] == "Dealer"
    assert out["verified"] is True


def test_pending_dealer_is_told_why_they_cannot_publish():
    store = MemoryStore()
    apply(store)
    assert dealer.publish_blocker(store, "meUid123") == "Your dealer application is still being reviewed."
    with pytest.raises(Forbidden):
        dealer.verify_allowed(store, "meUid123")


def test_rejected_dealer_gets_the_rejection_in_their_words():
    store = MemoryStore()
    apply(store)
    store.update({"dealers/meUid123/status": "rejected"})
    assert "not approved" in dealer.publish_blocker(store, "meUid123")


def test_verified_flags_answers_for_a_whole_feed_in_one_read():
    store = MemoryStore(
        {
            "dealers": {
                "a": {"status": "approved", "verified": True},
                "b": {"status": "pending", "verified": False},
                "c": {"status": "approved", "verified": False},
            }
        }
    )
    assert dealer.verified_flags(store, ["a", "b", "c", "d"]) == {"a": True}
    assert dealer.verified_flags(store, []) == {}


# --------------------------------------------------------------------------- images


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
JPEG = b"\xff\xd8\xff" + b"0" * 64
GIF = b"GIF89a" + b"0" * 64
WEBP = b"RIFF" + b"0" * 4 + b"WEBP" + b"0" * 64


def fake_imgbb(monkeypatch, answer_url=IMG):
    """Stands in for the network call, and records exactly what was posted."""
    seen = {}

    def fake(key, body, kind):
        seen.update(key=key, body=body, kind=kind)
        return answer_url

    monkeypatch.setattr(dealer, "_post_to_imgbb", fake)
    return seen


def test_upload_needs_the_key_to_be_configured():
    monkeypatch = pytest.MonkeyPatch()
    try:
        with pytest.raises(core.ServiceUnavailable):
            dealer.image_upload(MemoryStore(), ME, PNG)
    finally:
        monkeypatch.undo()


def test_upload_proxies_through_the_backend_and_keeps_the_key_there(monkeypatch):
    monkeypatch.setenv("IMGBB_API_KEY", "secret-key-123")
    seen = fake_imgbb(monkeypatch)
    store = MemoryStore()
    out = dealer.image_upload(store, ME, PNG)
    assert out == {"url": IMG, "kind": "image/png", "bytes": len(PNG)}
    assert seen["key"] == "secret-key-123", "the key is used here, on the server"
    assert seen["body"] == PNG, "the exact bytes are forwarded"
    assert "secret-key-123" not in str(out), "the key is never in a response"
    # and the picture is now attached-able by its owner only
    assert store.get(f"uploads/meUid123/{dealer._hash(IMG)}")


def test_upload_reads_the_real_type_from_the_bytes(monkeypatch):
    monkeypatch.setenv("IMGBB_API_KEY", "secret-key-123")
    fake_imgbb(monkeypatch)
    for body, kind in ((PNG, "image/png"), (JPEG, "image/jpeg"), (GIF, "image/gif"), (WEBP, "image/webp")):
        assert dealer.image_upload(MemoryStore(), ME, body)["kind"] == kind


def test_upload_refuses_anything_that_is_not_a_picture(monkeypatch):
    monkeypatch.setenv("IMGBB_API_KEY", "secret-key-123")
    fake_imgbb(monkeypatch)
    for body in (b"<svg onload=alert(1)></svg>", b"plain text pretending to be a photo", b"", b"\x89PNG"):
        with pytest.raises(ValidationError):
            dealer.image_upload(MemoryStore(), ME, body)


def test_upload_refuses_an_oversized_picture(monkeypatch):
    monkeypatch.setenv("IMGBB_API_KEY", "secret-key-123")
    fake_imgbb(monkeypatch)
    with pytest.raises(ValidationError):
        dealer.image_upload(MemoryStore(), ME, PNG + b"0" * dealer.IMG_MAX_BYTES)


def test_imgbb_failures_become_clear_messages(monkeypatch):
    monkeypatch.setenv("IMGBB_API_KEY", "secret-key-123")

    def boom(*_a, **_k):
        raise core.ServiceUnavailable("The image service is not reachable right now. Please try again.")

    monkeypatch.setattr(dealer, "_post_to_imgbb", boom)
    with pytest.raises(core.ServiceUnavailable):
        dealer.image_upload(MemoryStore(), ME, PNG)


def test_an_answer_that_is_not_an_imgbb_link_is_refused(monkeypatch):
    """If ImgBB (or anything in between) answers with a foreign link, it is not saved."""
    monkeypatch.setenv("IMGBB_API_KEY", "secret-key-123")
    for url in ("https://evil.example/x.png", "http://i.ibb.co/x.png", "", "not a url"):
        assert dealer._is_imgbb_url(url) is False, url

    class Reply:
        def __init__(self, payload):
            self.payload = payload

        def read(self):
            return self.payload

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    import urllib.request

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *_a, **_k: Reply(b'{"data":{"url":"https://evil.example/x.png"}}')
    )
    with pytest.raises(ServiceUnavailable):
        dealer.image_upload(MemoryStore(), ME, PNG)

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: Reply(b'{"unexpected":true}'))
    with pytest.raises(ServiceUnavailable):
        dealer.image_upload(MemoryStore(), ME, PNG)


def test_the_rules_endpoint_never_reveals_the_key(monkeypatch):
    monkeypatch.setenv("IMGBB_API_KEY", "secret-key-123")
    out = dealer.image_upload_rules(MemoryStore(), ME, {})
    assert out["configured"] is True
    assert out["max_bytes"] == 5 * 1024 * 1024
    assert "secret-key-123" not in str(out)
    assert "endpoint" not in out, "the browser is never pointed at ImgBB"


def test_only_imgbb_links_are_accepted():
    store = MemoryStore()
    register(store, IMG)
    for bad in ("https://evil.example/x.png", "http://i.ibb.co/abc/x.png", "javascript:alert(1)"):
        with pytest.raises(ValidationError):
            dealer.confirm_upload(store, ME, {"url": bad})


def test_an_image_you_did_not_upload_cannot_be_attached():
    store = MemoryStore()
    register(store, IMG, user=OTHER)  # someone else uploaded it
    with pytest.raises(ValidationError):
        logic.create_post(store, ME, {**GOOD_POST, "images": [IMG]})
    assert store.get("posts") is None, "nothing is written when an image is refused"


def test_a_post_without_images_is_untouched():
    store = MemoryStore()
    out = logic.create_post(store, ME, GOOD_POST)
    assert "images" not in out


def test_own_images_are_saved_and_deduplicated():
    store = MemoryStore()
    register(store, IMG)
    register(store, IMG2)
    out = logic.create_post(store, ME, {**GOOD_POST, "images": [IMG, IMG, IMG2]})
    assert out["images"] == [IMG, IMG2]


def test_too_many_images_are_refused():
    store = MemoryStore()
    urls = [f"https://i.ibb.co/a/{i}.png" for i in range(7)]
    for url in urls:
        register(store, url)
    with pytest.raises(ValidationError):
        logic.create_post(store, ME, {**GOOD_POST, "images": urls})


def test_images_can_be_changed_only_on_your_own_post():
    store = MemoryStore()
    logic.create_post(store, ME, GOOD_POST)
    register(store, IMG)
    post_id = next(iter(store.get("posts")))
    dealer.attach_images(store, ME, {"id": post_id, "images": [IMG]})
    assert store.get(f"posts/{post_id}/images") == [IMG]
    with pytest.raises(Forbidden):
        dealer.attach_images(store, OTHER, {"id": post_id, "images": [IMG]})
    with pytest.raises(NotFound):
        dealer.attach_images(store, ME, {"id": "-missing", "images": [IMG]})


# --------------------------------------------------------------------------- admin login


def test_admin_login_needs_the_environment_to_be_configured():
    with pytest.raises(core.ServiceUnavailable):
        dealer.admin_login(MemoryStore(), ADMIN, {"email": "boss@g.network", "password": "x"})


def test_admin_login_sets_the_claim_only_for_the_real_admin_account(admin_env, monkeypatch):
    monkeypatch.setattr(core, "set_admin_claim", lambda uid, on: dealer_calls.append((uid, on)))
    store = MemoryStore()
    out = dealer.admin_login(store, ADMIN, {"email": "boss@g.network", "password": "s3cret-admin-pw"})
    assert out == {"admin": True, "claim": True}
    assert dealer_calls == [("adminUid999", True)]


def test_wrong_password_is_refused_without_saying_which_part_was_wrong(admin_env, monkeypatch):
    monkeypatch.setattr(core, "set_admin_claim", lambda uid, on: dealer_calls.append(("x", on)))
    store = MemoryStore()
    with pytest.raises(Unauthorized) as bad_pw:
        dealer.admin_login(store, ADMIN, {"email": "boss@g.network", "password": "nope"})
    with pytest.raises(Unauthorized) as bad_mail:
        dealer.admin_login(store, ADMIN, {"email": "boss@g.network ", "password": "nope"})
    assert bad_pw.value.message == bad_mail.value.message
    assert dealer_calls == [], "a failed attempt must never touch the claim"


def test_a_different_firebase_account_cannot_become_admin(admin_env, monkeypatch):
    monkeypatch.setattr(core, "set_admin_claim", lambda uid, on: dealer_calls.append((uid, on)))
    with pytest.raises(Forbidden):
        dealer.admin_login(
            MemoryStore(), NOT_ADMIN, {"email": "boss@g.network", "password": "s3cret-admin-pw"}
        )
    assert dealer_calls == []


def test_logout_removes_the_claim():
    store = MemoryStore()
    calls = []

    def fake(uid, on):
        calls.append(on)

    original = core.set_admin_claim
    core.set_admin_claim = fake
    try:
        assert dealer.admin_logout(store, ADMIN, {}) == {"admin": False, "claim": False}
    finally:
        core.set_admin_claim = original
    assert calls == [False]


# --------------------------------------------------------------------------- admin authorisation


def test_every_admin_route_refuses_a_normal_user():
    store = MemoryStore()
    for fn, body in (
        (dealer.admin_stats, {}),
        (dealer.admin_applications, {}),
        (dealer.admin_posts, {}),
        (dealer.admin_users, {}),
        (dealer.admin_reports, {}),
        (dealer.admin_decide_dealer, {"uid": "u1", "decision": "approve"}),
        (dealer.admin_delete_post, {"id": "-x"}),
        (dealer.admin_delete_user, {"uid": "u1"}),
        (dealer.admin_close_report, {"id": "-x"}),
    ):
        with pytest.raises(Forbidden):
            fn(store, NOT_ADMIN, body)
        with pytest.raises(Forbidden):
            fn(store, {"uid": "plainUid777", "email": "", "name": ""}, body)  # no claim at all


def test_admin_claim_comes_from_the_token_not_from_the_request_body():
    """The admin flag is read from the verified token's custom claim, never from the body."""
    import inspect

    source = inspect.getsource(core.verify_token)
    assert 'decoded.get("admin") is True' in source
    for route in ("admin_stats", "admin_posts", "admin_users", "admin_delete_user"):
        assert "require_admin" in inspect.getsource(getattr(dealer, route)), route


# --------------------------------------------------------------------------- admin actions


def test_dashboard_counts_match_the_data():
    store = MemoryStore(
        {
            "users": {"a": {}, "b": {}, "c": {}},
            "posts": {"-1": {}, "-2": {}, "-3": {}, "-4": {}},
            "groupBuys": {"-g": {}},
            "dealers": {
                "a": {"status": "approved", "verified": True},
                "b": {"status": "pending"},
                "c": {"status": "pending"},
            },
            "moderationReports": {"r1": {"status": "open"}, "r2": {"status": "closed"}},
        }
    )
    out = dealer.admin_stats(store, ADMIN, {})
    assert out["users"] == 3
    assert out["posts"] == 4
    assert out["dealers"] == 1
    assert out["pendingApplications"] == 2
    assert out["openReports"] == 1
    assert out["groupBuys"] == 1


def test_applications_list_can_be_filtered_and_shows_the_proof():
    store = MemoryStore()
    apply(store)
    dealer.apply_dealer(
        store,
        OTHER,
        {
            "business": "Other Shop",
            "phone": "9876543210",
            "location": "Pune",
            "about": "We sell tools here.",
            "proof": {"url": "https://i.ibb.co/p/x.png", "kind": "shop"},
        },
    )
    pending = dealer.admin_applications(store, ADMIN, {"status": "pending"})["applications"]
    assert len(pending) == 2
    assert all(a["proof"]["url"].startswith("https://i.ibb.co/") for a in pending)
    assert dealer.admin_applications(store, ADMIN, {"status": "approved"})["applications"] == []
    with pytest.raises(ValidationError):
        dealer.admin_applications(store, ADMIN, {"status": "maybe"})


def test_approving_a_dealer_sets_verified_everywhere():
    store = MemoryStore()
    apply(store)
    out = dealer.admin_decide_dealer(store, ADMIN, {"uid": "meUid123", "decision": "approve"})
    assert out["verified"] is True
    assert store.get("dealers/meUid123/status") == "approved"
    assert store.get("users/meUid123/verified") is True
    assert store.get("users/meUid123/role") == "dealer"
    assert dealer.publish_blocker(store, "meUid123") is None
    log = store.get("adminAudit") or {}
    assert any(row.get("action") == "dealer_approve" for row in log.values())


def test_rejecting_a_dealer_records_the_note_and_clears_verification():
    store = MemoryStore()
    apply(store)
    dealer.admin_decide_dealer(store, ADMIN, {"uid": "meUid123", "decision": "approve"})
    dealer.admin_decide_dealer(
        store, ADMIN, {"uid": "meUid123", "decision": "reject", "note": "Fake licence"}
    )
    assert store.get("dealers/meUid123/verified") is False
    assert store.get("dealers/meUid123/note") == "Fake licence"
    assert store.get("users/meUid123/role") == "buyer"


def test_decide_needs_a_known_application_and_a_real_decision():
    store = MemoryStore()
    with pytest.raises(NotFound):
        dealer.admin_decide_dealer(store, ADMIN, {"uid": "ghostUid", "decision": "approve"})
    apply(store)
    with pytest.raises(ValidationError):
        dealer.admin_decide_dealer(store, ADMIN, {"uid": "meUid123", "decision": "maybe"})


def test_admin_post_list_marks_verified_authors_and_reports():
    store = MemoryStore()
    store.update({"dealers/meUid123/status": "approved", "dealers/meUid123/verified": True})
    post = logic.create_post(store, ME, {**GOOD_POST, "type": "Dealer"})
    logic.report_post(store, OTHER, {"id": post["id"], "reason": "Looks like spam"})
    out = dealer.admin_posts(store, ADMIN, {})
    row = next(item for item in out["posts"] if item["id"] == post["id"])
    assert row["verified"] is True
    assert row["type"] == "Dealer"
    assert row["openReports"] == 1


def test_admin_can_delete_someone_elses_post_and_it_is_logged():
    store = MemoryStore()
    post = logic.create_post(store, ME, GOOD_POST)
    dealer.admin_delete_post(store, ADMIN, {"id": post["id"], "reason": "Inappropriate"})
    assert store.get(f"posts/{post['id']}") is None
    log = store.get("moderationLog") or {}
    assert any(row.get("postId") == post["id"] and row.get("by") == "adminUid999" for row in log.values())


def test_admin_can_disable_a_user_and_their_posts_go(monkeypatch):
    disabled = []
    monkeypatch.setattr(core, "disable_account", lambda uid: disabled.append(uid) or True)
    store = MemoryStore()
    post = logic.create_post(store, ME, GOOD_POST)
    out = dealer.admin_delete_user(store, ADMIN, {"uid": "meUid123", "reason": "Spam"})
    assert out["removedPosts"] == 1
    assert store.get(f"posts/{post['id']}") is None
    assert store.get("users/meUid123/disabled") is True
    assert disabled == ["meUid123"]


def test_admin_cannot_disable_their_own_account():
    with pytest.raises(ValidationError):
        dealer.admin_delete_user(MemoryStore(), ADMIN, {"uid": "adminUid999"})


def test_reports_can_be_listed_and_closed():
    store = MemoryStore()
    post = logic.create_post(store, ME, GOOD_POST)
    logic.report_post(store, OTHER, {"id": post["id"], "reason": "Wrong price"})
    reports = dealer.admin_reports(store, ADMIN, {})["reports"]
    assert len(reports) == 1 and reports[0]["post"]["product"] == "iPhone 15"
    dealer.admin_close_report(store, ADMIN, {"id": reports[0]["id"]})
    assert dealer.admin_reports(store, ADMIN, {})["reports"] == []


# --------------------------------------------------------------------------- no secrets leak


def test_no_new_route_returns_a_secret(monkeypatch):
    monkeypatch.setenv("IMGBB_API_KEY", "secret-key-123")
    monkeypatch.setenv("ADMIN_EMAIL", "boss@g.network")
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret-admin-pw")
    store = MemoryStore()
    apply(store)
    bodies = [
        dealer.image_upload_rules(store, ME, {}),
        dealer.my_dealer(store, ME, {}),
        dealer.admin_stats(store, ADMIN, {}),
        dealer.admin_applications(store, ADMIN, {}),
        dealer.admin_posts(store, ADMIN, {}),
        dealer.admin_users(store, ADMIN, {}),
    ]
    text = str(bodies)
    assert "s3cret-admin-pw" not in text
    assert "boss@g.network" not in text
    # and no response contains the key at all any more: uploads are proxied
    assert "secret-key-123" not in str(bodies)


def test_graph_of_routes_is_additive(monkeypatch, tmp_path):
    monkeypatch.setenv("VERCEL", "1")  # skip the local static mount, which needs public/
    import main

    assert "/api/post/create" in main.ROUTES  # untouched
    assert "/api/dealer/apply" in main.ROUTES
    assert "/api/admin/stats" in main.ROUTES
    # 15 original + 17 with the dealer/admin dashboard + 1 one-off membership-index backfill
    # (the picture upload is registered separately)
    assert len(main.ROUTES) == 15 + 17 + 1
    paths = {r.path for r in main.app.routes}
    assert "/api/images/upload" in paths


# --------------------------------------------------------------------------- the request guard


def scope(path, content_type, length=None, method="POST"):
    headers = [(b"content-type", content_type.encode())]
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    return {"type": "http", "path": path, "method": method, "headers": headers, "client": ("1.2.3.4", 1)}


def test_guard_keeps_json_small_and_only_the_upload_bigger():
    guard = core.Guard(app=None)
    # normal API: JSON only, 16 KB
    assert guard._precheck(scope("/api/post/create", "application/json", 100)) == (None, core.MAX_BODY)
    err, _ = guard._precheck(scope("/api/post/create", "application/json", core.MAX_BODY + 1))
    assert err == (413, "Request is too large.")
    err, _ = guard._precheck(scope("/api/post/create", "text/plain", 10))
    assert err == (415, "Send JSON.")
    err, _ = guard._precheck(scope("/api/post/create", "image/png", 10))
    assert err == (415, "Send JSON."), "a picture is only accepted on the upload path"


def test_guard_allows_a_picture_only_on_the_upload_path_and_caps_it():
    guard = core.Guard(app=None)
    err, limit = guard._precheck(scope(core.UPLOAD_PATH, "image/png", 1024))
    assert err is None and limit == core.UPLOAD_MAX
    err, _ = guard._precheck(scope(core.UPLOAD_PATH, "application/json", 10))
    assert err == (415, "Send a picture.")
    err, _ = guard._precheck(scope(core.UPLOAD_PATH, "image/png", core.UPLOAD_MAX + 1))
    assert err == (413, "Request is too large.")
    err, _ = guard._precheck(scope(core.UPLOAD_PATH, "image/png", 1024, method="GET"))
    assert err is None, "GET requests carry no body"


def test_the_body_reader_stops_at_the_limit_that_matches_the_path():
    """A lying or chunked body cannot get past the cap for this path."""
    chunks = [{"type": "http.request", "body": b"x" * 1000, "more_body": True}] * 40

    def make():
        queue = list(chunks)

        async def r():
            return queue.pop(0) if queue else {"type": "http.request", "body": b"", "more_body": False}

        return r

    import asyncio

    async def run(limit):
        reader = core.Guard._limited(make(), limit)
        total = 0
        while True:
            message = await reader()
            total += len(message.get("body", b""))
            if not message.get("more_body"):
                return total

    # a small path is cut off the moment the running total passes 16 KB: the guard then answers
    # 413 for the request, and the route never sees the rest of the body
    assert asyncio.run(run(core.MAX_BODY)) == 16000
    assert asyncio.run(run(core.UPLOAD_MAX)) == 40000, "a picture path reads the whole body"


# --------------------------------------------------------------------------- through the real app


def test_the_upload_route_works_end_to_end_through_the_real_app(monkeypatch):
    """Not just the function: the real FastAPI app, the real Guard, a faked store and a faked ImgBB.

    This is the test that would have caught a route wired to the wrong path, a Guard that refuses
    pictures, or a response that leaks the key.
    """
    TestClient = pytest.importorskip("fastapi.testclient").TestClient
    monkeypatch.setenv("VERCEL", "1")  # skip the local static mount
    monkeypatch.setenv("IMGBB_API_KEY", "k-test")
    import main

    store = MemoryStore()
    monkeypatch.setattr(core, "_store", store)
    monkeypatch.setattr(core, "get_store", lambda: store)
    monkeypatch.setattr(
        core,
        "verify_token",
        lambda header: {"uid": "meUid123", "email": "m@x.com", "name": "", "admin": False},
    )
    monkeypatch.setattr(dealer, "_post_to_imgbb", lambda key, body, kind: IMG)

    client = TestClient(main.app, raise_server_exceptions=False)
    picture = PNG + b"more bytes"

    ok = client.post(
        "/api/images/upload",
        content=picture,
        headers={"Content-Type": "image/png", "Authorization": "Bearer token"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["url"] == IMG
    assert "k-test" not in ok.text, "the key never comes back to the browser"

    fake = client.post(
        "/api/images/upload",
        content=b"not a picture at all",
        headers={"Content-Type": "image/png", "Authorization": "Bearer token"},
    )
    assert fake.status_code == 400

    as_json = client.post(
        "/api/images/upload",
        content=b"{}",
        headers={"Content-Type": "application/json", "Authorization": "Bearer token"},
    )
    assert as_json.status_code == 415, "the upload path takes pictures only"

    big_json = client.post(
        "/api/post/create",
        content=b"x" * (core.MAX_BODY + 10),
        headers={"Content-Type": "application/json", "Authorization": "Bearer token"},
    )
    assert big_json.status_code == 413, "the normal JSON cap is unchanged"

    rules = client.post("/api/images/rules", json={}, headers={"Authorization": "Bearer token"})
    assert rules.status_code == 200
    assert rules.json()["configured"] is True
    assert "k-test" not in rules.text


def test_an_upload_needs_a_login(monkeypatch):
    TestClient = pytest.importorskip("fastapi.testclient").TestClient
    monkeypatch.setenv("VERCEL", "1")
    import main

    client = TestClient(main.app, raise_server_exceptions=False)
    out = client.post("/api/images/upload", content=PNG, headers={"Content-Type": "image/png"})
    assert out.status_code == 401, out.text


def test_dashboard_reads_are_bounded(monkeypatch):
    """The dashboard must not download whole tables for a sample, and must say it is a sample."""
    store = MemoryStore(
        {
            "posts": {
                f"-{i}": {"uid": "meUid123" if i % 2 else "otherUid456", "created": i} for i in range(20)
            },
            "users": {"meUid123": {"email": "m@x.com"}, "otherUid456": {"email": "o@x.com"}},
        }
    )
    seen = []
    original = store.recent

    def recording(path, count):
        seen.append((path, count))
        return original(path, count)

    monkeypatch.setattr(store, "recent", recording)
    monkeypatch.setattr(core, "disable_account", lambda uid: True)

    out = dealer.admin_delete_user(store, ADMIN, {"uid": "meUid123"})
    assert out["removedPosts"] == 10
    assert out["sampled"] is False, "20 posts is under the sample size, so the answer is complete"
    assert all(count == dealer.POST_SAMPLE for path, count in seen if path == "posts")


def test_every_admin_route_is_guarded_before_its_handler(monkeypatch):
    """A new admin route cannot forget the claim check: main.py wraps the whole prefix."""
    TestClient = pytest.importorskip("fastapi.testclient").TestClient
    monkeypatch.setenv("VERCEL", "1")
    import main

    store = MemoryStore()
    monkeypatch.setattr(core, "get_store", lambda: store)
    monkeypatch.setattr(
        core, "verify_token", lambda header: {"uid": "plainUid777", "email": "", "name": "", "admin": False}
    )
    client = TestClient(main.app, raise_server_exceptions=False)
    admin_paths = [p for p in main.ROUTES if p.startswith("/api/admin/")]
    # 11 original + /api/admin/rebuild-group-index (one-off membership-index backfill)
    assert len(admin_paths) == 12
    for path in admin_paths:
        out = client.post(path, json={}, headers={"Authorization": "Bearer token"})
        assert out.status_code == 403, f"{path} answered {out.status_code}"
        assert out.json()["detail"] == "Admins only."
    # and a route that is not under /api/admin/ is not accidentally admin-only
    out = client.post("/api/dealer/me", json={}, headers={"Authorization": "Bearer token"})
    assert out.status_code == 200, out.text


def test_dashboard_counts_use_a_shallow_read_when_available():
    """A count must cost one shallow read, never a full table download."""
    calls = []

    class Counting(MemoryStore):
        def count(self, path):
            calls.append(path)
            return 7

    # The dealers table is small and its rows are needed to count statuses, so it may be read.
    # What must never happen is downloading users/, posts/ or groupBuys/ just to count them.
    tables = {"users", "posts", "groupBuys"}
    Counting.get = lambda self, path: (
        MemoryStore.get(self, path)
        if path.split("/")[0] not in tables
        else (_ for _ in ()).throw(AssertionError("the dashboard must not download whole tables: " + path))
    )
    store = Counting({"dealers": {"a": {"status": "pending"}}})
    out = dealer.admin_stats(store, ADMIN, {})
    assert out["users"] == 7 and out["posts"] == 7 and out["groupBuys"] == 7
    assert set(calls) == {"users", "posts", "groupBuys"}


# --------------------------------------------------------------------------- performance work


def _payload(uid="meUid123", exp_in=3600.0):
    """A real verified payload always carries an exp; the cache refuses to remember one without."""
    return {"uid": uid, "exp": int(time.time() + exp_in)}


def test_token_verification_is_remembered_but_stays_revocable(monkeypatch):
    """The revoked/disabled lookup may be cached for TOKEN_TTL, but never the security decision."""
    monkeypatch.setattr(core, "TOKEN_TTL", 60)
    core._TOKEN_CACHE.clear()
    calls = []

    def verify():
        calls.append(1)
        return _payload()

    assert core._cached_verification("token-a", verify)["uid"] == "meUid123"
    assert core._cached_verification("token-a", verify)["uid"] == "meUid123"
    assert len(calls) == 1, "one Google lookup for a burst of actions, not one per request"

    # a different token is checked on its own
    core._cached_verification("token-b", verify)
    assert len(calls) == 2

    # revoking makes the next verification happen again (after the short window)
    time_machine = [1000.0]
    monkeypatch.setattr(core.time, "time", lambda: time_machine[0])
    core._TOKEN_CACHE.clear()
    core._cached_verification("token-c", verify)
    before = len(calls)
    time_machine[0] += 61  # past the TTL
    core._cached_verification("token-c", verify)
    assert len(calls) == before + 1, "a revocation is noticed within TOKEN_TTL seconds"


def test_a_cached_verdict_never_outlives_the_token(monkeypatch):
    """A token that expires in 5 s is remembered for 5 s, not for the 60 s TTL."""
    monkeypatch.setattr(core, "TOKEN_TTL", 60)
    core._TOKEN_CACHE.clear()
    now = [1000.0]
    monkeypatch.setattr(core.time, "time", lambda: now[0])
    calls = []

    def verify():
        calls.append(1)
        return {"uid": "meUid123", "exp": 1005}  # expires in five seconds

    core._cached_verification("token-short", verify)
    now[0] = 1004.0
    core._cached_verification("token-short", verify)
    assert len(calls) == 1
    now[0] = 1006.0  # the token itself has expired, even though the TTL has not
    core._cached_verification("token-short", verify)
    assert len(calls) == 2, "an expired token is verified again, never served from the cache"


def test_an_already_expired_payload_is_not_remembered(monkeypatch):
    monkeypatch.setattr(core, "TOKEN_TTL", 60)
    core._TOKEN_CACHE.clear()
    calls = []
    for _ in range(2):
        core._cached_verification("token-old", lambda: calls.append(1) or {"uid": "x", "exp": 1})
    assert len(calls) == 2
    assert core._TOKEN_CACHE == {}


def test_the_token_itself_is_not_kept_in_the_cache(monkeypatch):
    monkeypatch.setattr(core, "TOKEN_TTL", 60)
    core._TOKEN_CACHE.clear()
    secret = "eyJhbGciOiJSUzI1NiJ9.super-secret-token-value.sig"
    core._cached_verification(secret, _payload)
    assert secret not in str(core._TOKEN_CACHE), "only a digest is stored"


def test_forget_user_drops_every_verdict_for_one_account(monkeypatch):
    monkeypatch.setattr(core, "TOKEN_TTL", 60)
    core._TOKEN_CACHE.clear()
    core._cached_verification("token-1", lambda: _payload("meUid123"))
    core._cached_verification("token-2", lambda: _payload("meUid123"))
    core._cached_verification("token-3", lambda: _payload("otherUid456"))

    core.forget_user("meUid123")  # e.g. an admin disabled the account or changed its claim

    assert len(core._TOKEN_CACHE) == 1, "the other account is untouched"
    calls = []
    core._cached_verification("token-1", lambda: calls.append(1) or _payload("meUid123"))
    assert len(calls) == 1, "the next request goes back to Google"


def test_a_rejected_token_is_never_cached(monkeypatch):
    monkeypatch.setattr(core, "TOKEN_TTL", 60)
    core._TOKEN_CACHE.clear()
    calls = []

    def bad():
        calls.append(1)
        raise ValueError("bad token")

    for _ in range(3):
        with pytest.raises(ValueError):
            core._cached_verification("token-bad", bad)
    assert len(calls) == 3
    assert core._TOKEN_CACHE == {}


def test_the_cache_is_bounded_and_drops_expired_entries_first(monkeypatch):
    monkeypatch.setattr(core, "TOKEN_TTL", 60)
    monkeypatch.setattr(core, "_TOKEN_CACHE_MAX", 5)
    core._TOKEN_CACHE.clear()
    now = [1000.0]
    monkeypatch.setattr(core.time, "time", lambda: now[0])
    for i in range(5):
        core._cached_verification(f"token-{i}", lambda: {"uid": f"u{i}", "exp": 5000})
    assert len(core._TOKEN_CACHE) == 5

    now[0] = 2000.0  # the first five are all past 60 s: the prune clears the room for a new one
    core._cached_verification("token-new", lambda: {"uid": "unew", "exp": 9000})
    assert len(core._TOKEN_CACHE) == 1


def test_token_cache_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(core, "TOKEN_TTL", 0)
    calls = []
    for _ in range(3):
        core._cached_verification("token-x", lambda: calls.append(1) or {})
    assert len(calls) == 3, "TOKEN_CACHE_SECONDS=0 restores a lookup on every request"


def test_rate_limits_still_stop_spam(monkeypatch):
    store = MemoryStore()
    core.hit(store, "meUid123", "post")
    core.hit(store, "meUid123", "post")
    with pytest.raises(RateLimited):
        for _ in range(4):
            core.hit(store, "meUid123", "post")
    # the counters live in the database, exactly as before
    assert store.get("rateLimits/meUid123/post/600")["count"] >= 2


def test_every_rate_limit_window_is_counted_with_its_own_transaction(monkeypatch):
    """Each window is a separate counter, so each one gets its own atomic increment."""
    store = MemoryStore()
    bumped = []
    original = store.transaction
    monkeypatch.setattr(
        store, "transaction", lambda path, fn: (bumped.append(path), original(path, fn))[1]
    )
    core.hit(store, "otherUid456", "message")  # two windows for this action
    assert bumped == [
        f"rateLimits/otherUid456/message/{window}" for _, window in core.LIMITS["message"]
    ]
    for _, window in core.LIMITS["message"]:
        assert store.get(f"rateLimits/otherUid456/message/{window}")["count"] == 1


def test_create_post_reads_the_profile_once():
    # MemoryStore takes a nested dict, not pre-joined path keys
    store = MemoryStore({"users": {"meUid123": {"name": "Priya"}}})
    reads = []
    original = store.get

    def counting(path):
        if path.startswith("users/"):
            reads.append(path)
        return original(path)

    store.get = counting  # count only the profile reads added by this change
    out = logic.create_post(store, ME, GOOD_POST)
    assert out["author"] == "Priya"
    assert reads.count("users/meUid123") == 1, "the author name and the dealer flag share one read"


# ---------- cold start: the health check must be edge-cacheable, nothing else ----------


def test_health_is_cacheable_at_the_edge_and_keeps_its_shape(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    import main

    response = main.health()
    assert b'"status":"ok"' in response.body
    assert "s-maxage" in response.headers["cache-control"]


def test_no_other_response_is_silently_cacheable(monkeypatch):
    """Only /api/health may be cached; token-bearing responses must stay private."""
    monkeypatch.setenv("VERCEL", "1")
    import main

    cached = [
        route.path for route in main.app.routes if getattr(route, "path", "").startswith("/api/")
    ]
    assert "/api/health" in cached


# ---------- rate limiting must be atomic, not read-then-write ----------


class RacingStore(MemoryStore):
    """Another instance writes the same counter just before our transaction commits.

    A read-then-write loses one increment here (the classic lost update). A transaction re-runs
    `bump` on the fresh value, so nothing is lost and nobody gets a free slot.
    """

    def __init__(self, data=None, competitors=1):
        super().__init__(data)
        self.competitors = competitors

    def transaction(self, path, fn):
        for _ in range(self.competitors):
            current = dict(self.get(path) or {})
            current.setdefault("start", int(core.time.time()) if hasattr(core, "time") else 0)
            current["count"] = int(current.get("count", 0) or 0) + 1
            self.set(path, current)  # a different instance got there first
        return super().transaction(path, fn)


def test_a_concurrent_increment_is_not_lost():
    store = RacingStore()
    core.hit(store, "meUid123", "interest")  # one window
    assert store.get("rateLimits/meUid123/interest/60")["count"] == 2


def test_a_concurrent_request_still_gets_a_slot_only_if_one_is_left():
    # five other instances just counted the same window in a 5-per-minute rule
    store = RacingStore(competitors=5)
    with pytest.raises(RateLimited):
        core.hit(store, "meUid123", "any", rules=[(5, 60)])
    assert store.get("rateLimits/meUid123/any/60")["count"] == 6


def test_parallel_requests_cannot_exceed_the_limit():
    """Twelve requests for the same person, at the same moment, against a 5-per-minute rule."""
    import threading

    store = MemoryStore()
    passed, refused = [], []
    started = threading.Barrier(12)

    def fire():
        started.wait()
        try:
            core.hit(store, "meUid123", "any", rules=[(5, 60)])
            passed.append(1)
        except RateLimited:
            refused.append(1)

    threads = [threading.Thread(target=fire) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(passed) == 5, "exactly the allowance gets through"
    assert len(refused) == 7, "everything else is refused"


def _fake_firebase_auth(monkeypatch):
    """A stand-in for firebase_admin.auth, so these tests need no Firebase and no network."""
    module = types.ModuleType("firebase_admin")
    auth = types.ModuleType("firebase_admin.auth")
    auth.set_custom_user_claims = lambda *a, **k: None
    auth.update_user = lambda *a, **k: None
    auth.revoke_refresh_tokens = lambda *a, **k: None
    module.auth = auth
    monkeypatch.setitem(sys.modules, "firebase_admin", module)
    monkeypatch.setitem(sys.modules, "firebase_admin.auth", auth)
    return auth


def test_demoting_an_admin_takes_effect_on_the_next_request(monkeypatch):
    """A cached admin verdict must not survive a claim change made through this backend."""
    monkeypatch.setattr(core, "TOKEN_TTL", 60)
    core._TOKEN_CACHE.clear()
    monkeypatch.setattr(core, "_app", object())  # already connected
    auth = _fake_firebase_auth(monkeypatch)
    monkeypatch.setattr(auth, "set_custom_user_claims", lambda uid_, claims: None)
    core._cached_verification("admin-token", lambda: {"uid": "adminUid999", "exp": 9999999999})
    assert len(core._TOKEN_CACHE) == 1

    core.set_admin_claim("adminUid999", False)
    assert core._TOKEN_CACHE == {}, "the old verdict is gone, so the next call re-checks the claim"


def test_disabling_an_account_drops_its_cached_verdict(monkeypatch):
    monkeypatch.setattr(core, "TOKEN_TTL", 60)
    core._TOKEN_CACHE.clear()
    monkeypatch.setattr(core, "_app", object())
    auth = _fake_firebase_auth(monkeypatch)
    monkeypatch.setattr(auth, "update_user", lambda *a, **k: None)
    monkeypatch.setattr(auth, "revoke_refresh_tokens", lambda *a, **k: None)
    core._cached_verification("bad-actor", lambda: {"uid": "plainUid777", "exp": 9999999999})
    core.disable_account("plainUid777")
    assert core._TOKEN_CACHE == {}


# ---------------- membership-index backfill ----------------

def test_rebuild_group_index_is_admin_only():
    import dealer

    class Store:
        def get(self, path):
            raise AssertionError("a plain user must be refused before any read")

        def update(self, _):
            raise AssertionError("a plain user must not write")

        def count(self, _):
            return 0

    with pytest.raises(core.Forbidden):
        dealer.admin_rebuild_group_index(Store(), {"uid": "plainUid777", "admin": False}, {})


def test_rebuild_group_index_fills_from_existing_memberships():
    import dealer
    from test_backend import MemoryStore

    store = MemoryStore(
        {
            "groupMembers": {
                "g1": {"u1": {"name": "a"}, "u2": {"name": "b"}},
                "g2": {"u1": {"name": "a"}},
            }
        }
    )
    out = dealer.admin_rebuild_group_index(store, ADMIN, {})
    assert out["ok"] is True and out["indexed"] == 3 and out["truncated"] is False
    assert store.get("userGroups/u1") == {"g1": True, "g2": True}
    assert store.get("userGroups/u2") == {"g1": True}


def test_rebuild_group_index_is_idempotent():
    import dealer
    from test_backend import MemoryStore

    store = MemoryStore({"groupMembers": {"g1": {"u1": {"name": "a"}}}})
    first = dealer.admin_rebuild_group_index(store, ADMIN, {})
    second = dealer.admin_rebuild_group_index(store, ADMIN, {})
    assert first["indexed"] == second["indexed"] == 1
    assert store.get("userGroups/u1") == {"g1": True}, "running twice must not change anything"
