"""Run: pytest -q   (no Firebase or FastAPI needed; the database is faked)."""
import asyncio
import json

import pytest

import core
import logic
from core import Forbidden, NotFound, RateLimited, ValidationError


class MemoryStore:
    def __init__(self, data=None):
        self.data = data or {}

    def _walk(self, path, create=False):
        core.safe_path(path)
        node, parts = self.data, path.split("/")
        for p in parts[:-1]:
            if not isinstance(node.get(p), dict):
                if not create:
                    return None, parts[-1]
                node[p] = {}
            node = node[p]
        return node, parts[-1]

    def get(self, path):
        node, last = self._walk(path)
        return None if node is None else node.get(last)

    def set(self, path, value):
        node, last = self._walk(path, True)
        node[last] = value

    def delete(self, path):
        node, last = self._walk(path)
        if node is not None:
            node.pop(last, None)

    def update(self, updates):
        for p, v in updates.items():
            self.delete(p) if v is None else self.set(p, v)

    def transaction(self, path, fn):
        # a real RTDB transaction returns the value it stored, and a None result DELETES the
        # path (that is how a toggle removes an interest); mirror both faithfully.
        v = fn(self.get(path))
        if v is None:
            self.delete(path)
        else:
            self.set(path, v)
        return v

    def recent(self, path, count):
        items = self.get(path) or {}
        return dict(sorted(items.items(), key=lambda kv: kv[1].get("created", 0) if isinstance(kv[1], dict) else 0)[-count:])


ME = {"uid": "meUid123", "email": "me@x.com", "name": ""}
OTHER = {"uid": "otherUid456", "email": "o@x.com", "name": ""}
GOOD_POST = {"category": "Electronics", "product": "iPhone 15", "location": "Pune, Maharashtra",
             "price": "55,000", "details": "Need 10 phones for the office."}


@pytest.fixture
def store():
    return MemoryStore()


# ---------------- validation
@pytest.mark.parametrize("bad", [None, [], True, "abc", "1e5", "1_000", "nan", "inf", "-5", "0", "1" * 20, 10**400, -1, 1e9])
def test_price_rejects(bad):
    with pytest.raises(ValidationError):
        core.price(bad)


@pytest.mark.parametrize("good,out", [(500, 500), ("1,299", 1299), ("99.6", 100), (12.2, 12)])
def test_price_accepts(good, out):
    assert core.price(good) == out


def test_inr_format():
    assert core.format_inr(55000) == "₹55,000" and core.format_inr(1234567) == "₹12,34,567" and core.format_inr(7) == "₹7"


def test_text_cleaning():
    assert core.text("a‮b​c\x00d", "X") == "abcd"          # bidi override, zero-width, NUL
    assert core.text("  hi   there ", "X") == "hi there"
    assert core.text("line1\n\n\n\nline2", "X", multiline=True) == "line1\n\nline2"
    assert core.text("क्‍ष", "X") == "क्‍ष"                 # Indic joiner is kept
    with pytest.raises(ValidationError):
        core.text("‮​  ", "X")
    with pytest.raises(ValidationError):
        core.text("x" * 101, "X")
    with pytest.raises(ValidationError):
        core.text("x" * 100000, "X")
    with pytest.raises(ValidationError):
        core.text({"a": 1}, "X")


@pytest.mark.parametrize("bad", ["../x", "a/../b", "", "a b", "uid\n", "a" * 129, "a.b", None, 5, "ab$"])
def test_uid_key_reject(bad):
    with pytest.raises(ValidationError):
        core.uid(bad)
    if bad != "a" * 129:
        with pytest.raises(ValidationError):
            core.key(bad)


def test_trailing_newline_not_accepted():  # the classic `$` regex bug
    with pytest.raises(ValidationError):
        core.uid("abcdef12\n")


@pytest.mark.parametrize("bad", ["abc", "+91 98765 4321a", "123456", "1" * 16, "<script>"])
def test_phone_rejects(bad):
    with pytest.raises(ValidationError):
        core.phone(bad)


def test_phone_ok():
    assert core.phone("+91 98765 43210") == "+91 98765 43210" and core.phone("") == ""


def test_safe_path():
    for bad in ["a//b", "../a", "a/", "/a", "a.b", "a$b", "x" * 301, "", None]:
        with pytest.raises(ValidationError):
            core.safe_path(bad)
    assert core.safe_path("posts/-abc/interests/u1") == "posts/-abc/interests/u1"


@pytest.mark.parametrize("field,val", [("category", "Hacking"), ("category", None), ("product", "x"),
                                       ("location", ""), ("details", "short"), ("price", "abc")])
def test_post_rejects(field, val):
    with pytest.raises(ValidationError):
        core.validate_post({**GOOD_POST, field: val})


def test_post_not_dict():
    for bad in [None, [], "x", 5]:
        with pytest.raises(ValidationError):
            core.validate_post(bad)


# ---------------- posts
def test_create_post_sets_server_fields(store):
    # Asking for a dealer listing without approval is refused with the reason (it used to be
    # silently downgraded to a Buyer post, which hid why the person could not sell).
    with pytest.raises(core.ApiError) as refused:
        logic.create_post(store, ME, {**GOOD_POST, "type": "Dealer"})
    assert refused.value.status == 403
    # the requested type is still never trusted: everything else below is set by the server
    r = logic.create_post(store, ME, {**GOOD_POST, "uid": "evil", "created": 1, "interests": {"a": 1}})
    p = store.get(f"posts/{r['id']}")
    assert p["uid"] == ME["uid"] and p["type"] == "Buyer" and p["created"] > 1000 and "interests" not in p
    assert p["targetPrice"] == "₹55,000" and p["author"] == "me"
    assert p["verified"] is False


def test_post_rate_limit(store):
    for _ in range(5):
        logic.create_post(store, ME, GOOD_POST)
    with pytest.raises(RateLimited):
        logic.create_post(store, ME, GOOD_POST)
    logic.create_post(store, OTHER, GOOD_POST)  # other users unaffected


def test_invalid_requests_still_count(store):
    for _ in range(5):
        with pytest.raises(ValidationError):
            logic.create_post(store, ME, {})
    with pytest.raises(RateLimited):
        logic.create_post(store, ME, {})


def test_delete_ownership(store):
    pid = logic.create_post(store, ME, GOOD_POST)["id"]
    with pytest.raises(Forbidden):
        logic.delete_post(store, OTHER, {"id": pid})
    assert store.get(f"posts/{pid}")
    logic.delete_post(store, ME, {"id": pid})
    assert store.get(f"posts/{pid}") is None
    with pytest.raises(NotFound):
        logic.delete_post(store, ME, {"id": pid})


@pytest.mark.parametrize("bad", [None, "../users", "a/b", 5, {}, ""])
def test_delete_bad_id(store, bad):
    with pytest.raises(ValidationError):
        logic.delete_post(store, ME, {"id": bad})


def test_interest_toggle(store):
    pid = logic.create_post(store, ME, GOOD_POST)["id"]
    assert logic.toggle_interest(store, OTHER, {"id": pid}) == {"interested": True, "count": 1}
    assert logic.toggle_interest(store, OTHER, {"id": pid}) == {"interested": False, "count": 0}
    with pytest.raises(ValidationError):
        logic.toggle_interest(store, ME, {"id": pid})
    with pytest.raises(NotFound):
        logic.toggle_interest(store, OTHER, {"id": "nope"})


# ---------------- profile
def test_profile_partial_update(store):
    logic.save_profile(store, ME, {"name": "Asha", "phone": "9876543210", "business": "AK"}, None)
    logic.save_profile(store, ME, {"name": "Asha K"}, None)  # signup-style: name only
    u = store.get(f"users/{ME['uid']}")
    assert u["name"] == "Asha K" and u["phone"] == "9876543210" and u["business"] == "AK"


def test_profile_ignores_extra_fields(store):
    logic.save_profile(store, ME, {"name": "Asha", "admin": True, "uid": "x"}, None)
    assert set(store.get(f"users/{ME['uid']}")) == {"name", "email", "updated"}


def test_profile_name_sync_failure_is_ignored(store):
    def boom(*a):
        raise RuntimeError("x")
    assert logic.save_profile(store, ME, {"name": "Asha"}, boom)["ok"]


def test_profile_bad(store):
    for d in [{}, {"name": "A"}, {"name": "Asha", "phone": "abc"}, []]:
        with pytest.raises(ValidationError):
            logic.save_profile(store, ME, d, None)


# ---------------- messages
def lookup_ok(uid):
    return {"name": "Other", "email": "o@x.com"}


def test_send_message_creates_both_inbox_entries(store):
    pid = logic.create_post(store, OTHER, GOOD_POST)["id"]
    r = logic.send_message(store, ME, {"to": OTHER["uid"], "text": "Hello", "post": pid}, lookup_ok)
    chat = logic.chat_id(ME["uid"], OTHER["uid"])
    assert r["chatId"] == chat == logic.chat_id(OTHER["uid"], ME["uid"])
    assert store.get(f"userChats/{ME['uid']}/{chat}")["unread"] is False
    theirs = store.get(f"userChats/{OTHER['uid']}/{chat}")
    assert theirs["unread"] is True and theirs["product"] == "iPhone 15"
    assert list(store.get(f"chats/{chat}/messages").values())[0]["re"] == "iPhone 15"


def test_product_tag_only_for_recipients_post(store):
    pid = logic.create_post(store, ME, GOOD_POST)["id"]  # my own post, not OTHER's
    logic.send_message(store, ME, {"to": OTHER["uid"], "text": "Hi", "post": pid}, lookup_ok)
    chat = logic.chat_id(ME["uid"], OTHER["uid"])
    assert "re" not in list(store.get(f"chats/{chat}/messages").values())[0]


def test_message_rejects(store):
    with pytest.raises(ValidationError):
        logic.send_message(store, ME, {"to": ME["uid"], "text": "x"}, lookup_ok)
    with pytest.raises(ValidationError):
        logic.send_message(store, ME, {"to": OTHER["uid"], "text": "  "}, lookup_ok)
    with pytest.raises(ValidationError):
        logic.send_message(store, ME, {"to": "../x", "text": "hi"}, lookup_ok)
    with pytest.raises(ValidationError):
        logic.send_message(store, ME, {"to": OTHER["uid"], "text": "x" * 1001}, lookup_ok)
    with pytest.raises(NotFound):
        logic.send_message(store, ME, {"to": OTHER["uid"], "text": "hi"}, lambda u: None)


def test_pair_rate_limit_is_per_person(store):
    for _ in range(15):
        logic.send_message(store, ME, {"to": OTHER["uid"], "text": "hi"}, lookup_ok)
    with pytest.raises(RateLimited):
        logic.send_message(store, ME, {"to": OTHER["uid"], "text": "hi"}, lookup_ok)
    logic.send_message(store, ME, {"to": "thirdUid789", "text": "hi"}, lookup_ok)  # others still fine


def test_mark_read(store):
    logic.send_message(store, ME, {"to": OTHER["uid"], "text": "hi"}, lookup_ok)
    logic.mark_read(store, OTHER, {"to": ME["uid"]})
    assert store.get(f"userChats/{OTHER['uid']}/{logic.chat_id(ME['uid'], OTHER['uid'])}")["unread"] is False
    logic.mark_read(store, OTHER, {"to": "unknownUid99"})  # no chat: harmless, creates nothing
    assert store.get("userChats/otherUid456/" + logic.chat_id("otherUid456", "unknownUid99")) is None


# ---------------- group buys
def test_similarity():
    assert logic.name_similarity("iPhone 15", "iphone 15 pro") > 0.5
    assert logic.name_similarity("iPhone", "Tractor") < 0.5
    assert logic.location_similarity("Pune, MH", "pune") == 1.0
    assert logic.location_similarity("Pune, MH", "Mumbai, MH") == 0.5
    assert logic.price_similarity(100, 100) == 1 and logic.price_similarity(None, 5) == 0.5
    assert logic.price_similarity("junk", 5) == 0.5


def test_find_matches(store):
    for who, prod, loc, price in [(OTHER, "iPhone 15", "Pune", 54000), ({"uid": "u3333333", "email": "", "name": ""}, "iphone 15 pro", "Pune", 56000),
                                  ({"uid": "u4444444", "email": "", "name": ""}, "Tractor", "Delhi", 90000)]:
        logic.create_post(store, who, {**GOOD_POST, "product": prod, "location": loc, "price": price})
    r = logic.find_matches(store, ME, {"product": "iPhone 15", "location": "Pune", "price": 55000})
    assert len(r["matches"]) == 2 and r["summary"]["groupSize"] == 3
    assert all("Tractor" not in m["product"] for m in r["matches"])
    mine = logic.create_post(store, ME, GOOD_POST)["id"]
    assert all(m["uid"] != ME["uid"] for m in logic.find_matches(store, ME, {"postId": mine})["matches"])


def test_find_matches_survives_corrupt_data(store):
    store.set("posts/bad1", "junk")
    store.set("posts/bad2", {"created": 1, "product": ["x"], "targetPriceValue": "abc", "uid": "z"})
    logic.find_matches(store, ME, {"product": "iPhone"})
    with pytest.raises(ValidationError):
        logic.find_matches(store, ME, {})


# ---------------- ids
def test_ids():
    a, b = core.new_key(), core.new_key()
    assert a != b and core.key(a) == a and a.startswith("-")


# ---------------- Guard middleware (real ASGI calls, no server needed)
async def inner_app(scope, receive, send):
    if scope["path"] == "/api/boom":
        raise RuntimeError("secret internals")
    body = b""
    while True:
        m = await receive()
        body += m.get("body", b"")
        if not m.get("more_body"):
            break
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": json.dumps({"len": len(body)}).encode()})


def call(path="/api/x", method="POST", headers=None, body=b"", guard=None, chunks=None):
    guard = guard or core.Guard(inner_app)
    h = [(b"content-type", b"application/json")] if headers is None else headers
    if headers is None and body:
        h.append((b"content-length", str(len(body)).encode()))
    scope = {"type": "http", "path": path, "method": method, "headers": h, "client": ("1.2.3.4", 1)}
    parts = chunks or [body]
    q = [{"type": "http.request", "body": c, "more_body": i < len(parts) - 1} for i, c in enumerate(parts)]
    out = []

    async def receive():
        return q.pop(0) if q else {"type": "http.disconnect"}

    async def send(m):
        out.append(m)

    asyncio.run(guard(scope, receive, send))
    start = out[0]
    return start["status"], dict(start["headers"]), (json.loads(out[1]["body"]) if len(out) > 1 else None)


def test_guard_headers_and_ok():
    s, h, b = call(body=b"{}")
    assert s == 200 and h[b"x-content-type-options"] == b"nosniff" and h[b"x-frame-options"] == b"DENY"
    assert h[b"cache-control"] == b"no-store" and b"x-request-id" in h


def test_guard_blocks_big_and_wrong_type():
    assert call(body=b"x" * (core.MAX_BODY + 1))[0] == 413
    assert call(headers=[(b"content-type", b"text/plain")], body=b"{}")[0] == 415
    assert call(headers=[])[0] == 415
    assert call(headers=[(b"content-type", b"application/json"), (b"content-length", b"abc")])[0] == 400


def test_guard_stops_lying_content_length():
    """A content-length that under-reports must not slip an oversized body through.

    The guarantee is unchanged - no handler ever sees more than MAX_BODY bytes - but the answer is
    now the honest 413 instead of a 200 with a silently emptied body. Every other guard response
    already names its reason; this one was the exception.
    """
    h = [(b"content-type", b"application/json"), (b"content-length", b"10")]
    s, _, b = call(headers=h, chunks=[b"x" * 10000, b"x" * 10000])
    assert s == 413 and b["detail"] == "Request is too large."
    # and the app was never handed more than the cap on the way to that answer
    assert b.get("len", 0) <= core.MAX_BODY


def test_guard_hides_crashes():
    s, h, b = call(path="/api/boom", body=b"{}")
    assert s == 500 and "secret" not in json.dumps(b) and "ref " in b["detail"] and b"x-content-type-options" in h


def test_guard_ip_throttle(monkeypatch):
    monkeypatch.setattr(core, "IP_LIMIT", (3, 60))
    g = core.Guard(inner_app)
    codes = [call(body=b"{}", guard=g)[0] for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]


def test_guard_page_headers_not_api_csp():
    s, h, _ = call(path="/home.html", method="GET", headers=[])
    assert h[b"x-content-type-options"] == b"nosniff" and b"content-security-policy" not in h


# ---------------- token header parsing (fails before Firebase is ever touched)
@pytest.mark.parametrize("hdr", [None, "", "Bearer", "Bearer ", "Basic abc", "Bearer a b", "x" * 5000, 5, "Bearer  tok"])
def test_token_header_rejected(hdr):
    with pytest.raises(core.Unauthorized):
        core.verify_token(hdr)


# ---------------- edit / report / duplicates
def test_edit_post(store):
    pid = logic.create_post(store, ME, GOOD_POST)["id"]
    with pytest.raises(Forbidden):
        logic.edit_post(store, OTHER, {"id": pid, "details": "Hacked details here"})
    with pytest.raises(ValidationError):
        logic.edit_post(store, ME, {"id": pid})
    with pytest.raises(ValidationError):
        logic.edit_post(store, ME, {"id": pid, "price": "-3"})
    logic.edit_post(store, ME, {"id": pid, "price": 60000, "uid": "evil", "details": "Now need 12 phones."})
    p = store.get(f"posts/{pid}")
    assert p["targetPrice"] == "₹60,000" and p["uid"] == ME["uid"] and p["details"] == "Now need 12 phones."


def test_report_post(store):
    pid = logic.create_post(store, ME, GOOD_POST)["id"]
    logic.report_post(store, OTHER, {"id": pid, "reason": "Looks like spam"})
    logic.report_post(store, OTHER, {"id": pid, "reason": "Still spam"})  # same slot, not a second report
    reports = store.get("moderationReports")
    assert list(reports) == [f"{pid}_{OTHER['uid']}"] and reports[f"{pid}_{OTHER['uid']}"]["reason"] == "Still spam"
    with pytest.raises(ValidationError):
        logic.report_post(store, OTHER, {"id": pid, "reason": "x"})
    with pytest.raises(NotFound):
        logic.report_post(store, OTHER, {"id": "nope", "reason": "spam spam"})


def test_check_duplicates(store):
    logic.create_post(store, OTHER, GOOD_POST)
    r = logic.check_duplicates(store, ME, GOOD_POST)
    assert r["possibleDuplicate"] and r["matches"][0]["yours"] is False
    assert not logic.check_duplicates(store, ME, {**GOOD_POST, "product": "Tractor"})["possibleDuplicate"]


# ---------------- group buys
GROUP = {"category": "Electronics", "product": "iPhone 15", "location": "Pune", "price": 54000,
         "details": "Bulk order of ten phones.", "minMembers": 2, "maxMembers": 3, "deadlineDays": 7}


@pytest.mark.parametrize("field,val", [("minMembers", 1), ("minMembers", 2.5), ("maxMembers", 1), ("maxMembers", 5000),
                                       ("deadlineDays", 0), ("deadlineDays", 91), ("deadlineDays", True),
                                       ("category", "Nope"), ("price", 0), ("minMembers", "2")])
def test_group_rejects(store, field, val):
    with pytest.raises(ValidationError):
        logic.create_group(store, ME, {**GROUP, field: val})


def test_group_min_over_max(store):
    with pytest.raises(ValidationError):
        logic.create_group(store, ME, {**GROUP, "minMembers": 5, "maxMembers": 3})


def test_group_flow(store):
    gid = logic.create_group(store, ME, GROUP)["id"]
    assert store.get(f"groupBuys/{gid}")["memberCount"] == 1 and store.get(f"groupMembers/{gid}/{ME['uid']}")
    r = logic.join_group(store, OTHER, {"id": gid})
    assert r == {"joined": True, "memberCount": 2, "ready": True}
    with pytest.raises(core.ApiError) as e:
        logic.join_group(store, OTHER, {"id": gid})  # same person twice
    assert e.value.status == 409 and store.get(f"groupBuys/{gid}/memberCount") == 2
    logic.join_group(store, {"uid": "third1234", "email": "", "name": ""}, {"id": gid})
    with pytest.raises(core.ApiError) as e:
        logic.join_group(store, {"uid": "fourth123", "email": "", "name": ""}, {"id": gid})  # full (max 3)
    assert e.value.status == 409
    assert store.get(f"groupBuys/{gid}/memberCount") == 3 and not store.get(f"groupMembers/{gid}/fourth123")
    assert logic.leave_group(store, OTHER, {"id": gid})["memberCount"] == 2
    assert logic.leave_group(store, OTHER, {"id": gid})["memberCount"] == 2  # leaving twice changes nothing
    with pytest.raises(ValidationError):
        logic.leave_group(store, ME, {"id": gid})  # organizer
    with pytest.raises(Forbidden):
        logic.close_group(store, OTHER, {"id": gid})
    logic.close_group(store, ME, {"id": gid})
    with pytest.raises(core.ApiError):
        logic.join_group(store, OTHER, {"id": gid})  # closed


def test_group_expired(store):
    gid = logic.create_group(store, ME, GROUP)["id"]
    store.set(f"groupBuys/{gid}/deadline", 1)
    with pytest.raises(core.ApiError) as e:
        logic.join_group(store, OTHER, {"id": gid})
    assert e.value.status == 409


def test_group_missing(store):
    with pytest.raises(NotFound):
        logic.join_group(store, OTHER, {"id": "nope"})


# ---------------- the membership index (userGroups/{uid}) ----------------
# The page reads this index to answer "which groups am I in?" with one read. Nothing ever wrote
# it, so those reads always fell through to one probe per group. These tests make the index a
# promise: it exists exactly while the membership exists.


def test_create_group_indexes_the_organizer(store):
    gid = logic.create_group(store, ME, GROUP)["id"]
    assert store.get(f"userGroups/{ME['uid']}/{gid}") is True


def test_join_group_indexes_the_member(store):
    gid = logic.create_group(store, ME, GROUP)["id"]
    logic.join_group(store, OTHER, {"id": gid})
    assert store.get(f"userGroups/{OTHER['uid']}/{gid}") is True


def test_leave_group_removes_the_index_row(store):
    gid = logic.create_group(store, ME, GROUP)["id"]
    logic.join_group(store, OTHER, {"id": gid})
    logic.leave_group(store, OTHER, {"id": gid})
    assert store.get(f"userGroups/{OTHER['uid']}/{gid}") is None
    assert store.get(f"groupMembers/{gid}/{OTHER['uid']}") is None


def test_a_rejected_join_leaves_no_index_row(store):
    gid = logic.create_group(store, ME, GROUP)["id"]  # max 3, organizer counts as one
    logic.join_group(store, OTHER, {"id": gid})
    logic.join_group(store, {"uid": "third1234", "email": "", "name": ""}, {"id": gid})
    with pytest.raises(core.ApiError):  # the group is now full
        logic.join_group(store, {"uid": "fourth123", "email": "", "name": ""}, {"id": gid})
    assert store.get("userGroups/fourth123/" + gid) is None, "a failed join must not be indexed"
    assert store.get(f"groupMembers/{gid}/fourth123") is None


def test_a_duplicate_join_does_not_double_index(store):
    gid = logic.create_group(store, ME, GROUP)["id"]
    logic.join_group(store, OTHER, {"id": gid})
    with pytest.raises(core.ApiError):
        logic.join_group(store, OTHER, {"id": gid})
    rows = store.get(f"userGroups/{OTHER['uid']}")
    assert rows == {gid: True}, "one row per membership, never two"


def test_index_matches_memberships_after_a_full_round_trip(store):
    """The invariant the frontend relies on: the index and the real memberships agree."""
    gid = logic.create_group(store, ME, GROUP)["id"]
    third = {"uid": "third1234", "email": "", "name": ""}
    logic.join_group(store, OTHER, {"id": gid})
    logic.join_group(store, third, {"id": gid})
    logic.leave_group(store, OTHER, {"id": gid})

    members = store.get(f"groupMembers/{gid}") or {}
    for uid in (ME["uid"], OTHER["uid"], third["uid"]):
        indexed = bool((store.get(f"userGroups/{uid}") or {}).get(gid))
        # leave_group writes None rather than deleting the key, so a membership is "present"
        # only when its row is truthy - the same rule the index must follow
        present = bool(members.get(uid))
        assert indexed == present, f"index disagrees with groupMembers for {uid}"
