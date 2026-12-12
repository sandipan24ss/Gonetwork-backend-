"""logic.py - what each page's request actually does (file 2 of 3).

  post.html      -> create_post
  home.html      -> delete_post, toggle_interest, save_profile
  messages.html  -> send_message, mark_read
  group buys     -> find_matches, check_duplicates, create_group, join_group, leave_group, close_group
  any post       -> edit_post, report_post

Every function takes (store, user, data): the database door, the checked login
(from core.verify_token) and the raw JSON from the page. Order inside each one:
rate limit -> validate -> check ownership -> write.
"""
import difflib
import re
import statistics
from collections import Counter

import core
import dealer
from core import Forbidden, NotFound, ValidationError


def _begin(store, user, action):
    """Rate limit first, so spam is stopped before it costs any real work."""
    core.hit(store, user["uid"], "any")
    core.hit(store, user["uid"], action)


def _display_name(store, user, profile=None):
    """The name to stamp on a post or chat. `profile` saves a database read when the caller
    has already loaded users/{uid} for the same request."""
    if not isinstance(profile, dict):
        profile = store.get(f"users/{user['uid']}") if profile is None else {}
    profile = profile if isinstance(profile, dict) else {}
    email = user.get("email") or ""
    return str(profile.get("name") or user.get("name") or (email.split("@")[0] if email else "GoNetwork user"))


def _get_post(store, post_id):
    post = store.get(f"posts/{post_id}")
    if not isinstance(post, dict):
        raise NotFound("That post no longer exists.")
    return post


# --------------------------------------------------------------------------- post.html


def create_post(store, user, data):
    data = core.require_dict(data)
    _begin(store, user, "post")
    clean = core.validate_post(data)  # only these 5 fields are ever read from the browser
    # Buyer posts behave exactly as before. A request asking for "type": "Dealer" is honoured
    # only when the database says this person is an approved dealer, so the badge can never
    # be forged from the browser.
    my_profile = store.get(f"users/{user['uid']}")
    verified = dealer.is_verified(store, user["uid"])
    wants_dealer = str(data.get("type") or "").lower() == "dealer"
    if wants_dealer and not verified:
        # Asked for a dealer listing without approval: say so. Silently turning it into a Buyer
        # post hides the reason the person cannot sell, so the blocker message is raised instead.
        dealer.verify_allowed(store, user["uid"])
    author = _display_name(store, user, profile=my_profile)
    role = "Dealer" if wants_dealer and verified else "Buyer"
    images = dealer._clean_images(store, clean["images"], user["uid"]) if clean["images"] else []
    key = core.new_key()
    post = {
        "uid": user["uid"],  # from the checked login token, never from the request
        "author": author,
        "type": role,
        # the badge means "this is a dealer listing by a verified dealer": a verified dealer's
        # BUYER post must not show it.
        "verified": bool(verified and role == "Dealer"),
        "category": clean["category"],
        "product": clean["product"],
        "location": clean["location"],
        "details": clean["details"],
        "targetPrice": core.format_inr(clean["price"]),
        "targetPriceValue": clean["price"],
        "created": core.now_ms(),
    }
    if images:
        post["images"] = images
    store.set(f"posts/{key}", post)
    return {"id": key, **post}


def edit_post(store, user, data):
    data = core.require_dict(data)
    post_id = core.key(data.get("id"))
    _begin(store, user, "edit")
    post = _get_post(store, post_id)
    if post.get("uid") != user["uid"]:
        raise Forbidden("You can only edit your own posts.")
    changes = {}
    if data.get("details") is not None:
        changes["details"] = core.text(data["details"], "Post details", min_len=10, max_len=1000, multiline=True)
    if data.get("location") is not None:
        changes["location"] = core.text(data["location"], "Location", min_len=2, max_len=80)
    if data.get("price") is not None:
        value = core.price(data["price"])
        changes.update(targetPriceValue=value, targetPrice=core.format_inr(value))
    if data.get("images") is not None:
        changes["images"] = dealer._clean_images(store, data["images"], user["uid"]) or None
    if not changes:
        raise ValidationError("Nothing to change.")
    changes["updated"] = core.now_ms()
    store.update({f"posts/{post_id}/{k}": v for k, v in changes.items()})
    return {"ok": True, "changes": changes}


def report_post(store, user, data):
    data = core.require_dict(data)
    post_id = core.key(data.get("id"))
    _begin(store, user, "report")
    reason = core.text(data.get("reason"), "Reason", min_len=3, max_len=300, multiline=True)
    _get_post(store, post_id)
    # one report per person per post (sending again just replaces it)
    store.set(f"moderationReports/{post_id}_{user['uid']}", {
        "postId": post_id, "reporter": user["uid"], "reason": reason,
        "status": "open", "created": core.now_ms()})
    return {"ok": True}


# --------------------------------------------------------------------------- home.html


def delete_post(store, user, data):
    post_id = core.key(core.require_dict(data).get("id"))
    _begin(store, user, "delete")
    post = _get_post(store, post_id)
    if post.get("uid") != user["uid"]:
        raise Forbidden("You can only delete your own posts.")
    store.delete(f"posts/{post_id}")
    _close_reports_for(store, post_id)
    return {"ok": True}


def _close_reports_for(store, post_id):
    """Close the open moderation reports aimed at a post that no longer exists.

    Reports are keyed `{postId}_{uid}` (logic.report_post), so they are found by reading the
    moderationReports keys and matching the post id - never by downloading every report row.
    Closed, not deleted: the moderation history stays truthful about what was reported.
    """
    rows = store.get("moderationReports")
    if not isinstance(rows, dict):
        return 0
    prefix = f"{post_id}_"
    closed = {
        f"moderationReports/{key}/status": "closed"
        for key, row in rows.items()
        if key.startswith(prefix) and isinstance(row, dict) and row.get("status") == "open"
    }
    if closed:
        store.update(closed)
    return len(closed)


def toggle_interest(store, user, data):
    post_id = core.key(core.require_dict(data).get("id"))
    _begin(store, user, "interest")
    post = _get_post(store, post_id)
    if post.get("uid") == user["uid"]:
        raise ValidationError("You can't show interest in your own post.")
    path = f"posts/{post_id}/interests/{user['uid']}"
    seen = {}

    def flip(current):
        # one transaction decides "was I interested?" and writes the answer, so two taps racing
        # each other cannot both read the same old value and leave the wrong final state.
        seen["interested"] = not bool(current)
        return True if seen["interested"] else None

    store.transaction(path, flip)
    interested = seen["interested"]
    interests = store.get(f"posts/{post_id}/interests")
    return {"interested": interested, "count": len(interests) if isinstance(interests, dict) else 0}


def save_profile(store, user, data, on_name_change=core.set_display_name):
    core.require_dict(data)
    _begin(store, user, "profile")
    clean = core.validate_profile(data)
    uid = user["uid"]
    # Only fields the page actually sent are changed, so signing up with just a name
    # never wipes a phone number that was saved earlier.
    fields = {k: v for k, v in clean.items() if k == "name" or k in data}
    updates = {f"users/{uid}/{k}": v for k, v in fields.items()}
    updates[f"users/{uid}/email"] = user.get("email", "")
    updates[f"users/{uid}/updated"] = core.now_ms()
    store.update(updates)
    if on_name_change:
        try:
            on_name_change(uid, clean["name"])
        except Exception:
            core.log.warning("Could not sync display name", exc_info=True)  # profile is saved; best effort
    return {"ok": True, "profile": fields}


# --------------------------------------------------------------------------- messages.html
# chats/{chatId}/messages/{id}   the conversation
# userChats/{uid}/{chatId}       each person's inbox entry
# chatId = the two user ids, sorted, joined with "_"


def chat_id(a, b):
    return "_".join(sorted([a, b]))


def send_message(store, user, data, lookup=core.lookup_user):
    core.require_dict(data)
    _begin(store, user, "message")
    clean = core.validate_message(data)
    me, to = user["uid"], clean["to"]
    if to == me:
        raise ValidationError("You can't message yourself.")
    core.hit(store, me, f"pair-{to}", core.LIMITS["pair"])
    other = lookup(to)
    if other is None:
        raise NotFound("That user doesn't exist.")

    chat = chat_id(me, to)
    product = post_author = ""
    if clean["post"]:
        post = store.get(f"posts/{clean['post']}")
        # The product name is only used if that post really belongs to the person being messaged.
        if isinstance(post, dict) and post.get("uid") == to:
            product = str(post.get("product", ""))[:80]
            post_author = str(post.get("author", ""))[:60]

    my_profile = store.get(f"users/{me}")  # read once, reused for my display name below
    mine = store.get(f"userChats/{me}/{chat}")
    theirs = store.get(f"userChats/{to}/{chat}")
    mine = mine if isinstance(mine, dict) else {}
    theirs = theirs if isinstance(theirs, dict) else {}
    other_email = other.get("email") or ""
    other_name = (
        store.get(f"users/{to}/name")
        or post_author
        or other.get("name")
        or (other_email.split("@")[0] if other_email else "")
        or "GoNetwork user"
    )
    my_name = _display_name(store, user, profile=my_profile)

    key, now = core.new_key(), core.now_ms()
    message = {"from": me, "text": clean["text"], "created": now}
    if product:
        message["re"] = product
    preview = clean["text"][:200]
    store.update({
        f"chats/{chat}/messages/{key}": message,
        f"userChats/{me}/{chat}": {
            "withUid": to, "withName": str(other_name)[:60], "lastMessage": preview,
            "lastTime": now, "unread": False, "product": product or mine.get("product", ""),
        },
        f"userChats/{to}/{chat}": {
            "withUid": me, "withName": my_name[:60], "lastMessage": preview,
            "lastTime": now, "unread": True, "product": product or theirs.get("product", ""),
        },
    })
    return {"id": key, "chatId": chat, "created": now}


def mark_read(store, user, data):
    to = core.uid(core.require_dict(data).get("to"), "Recipient")
    _begin(store, user, "read")
    path = f"userChats/{user['uid']}/{chat_id(user['uid'], to)}"
    if store.get(path):
        store.update({f"{path}/unread": False})
    return {"ok": True}


# --------------------------------------------------------------------------- group buys
# Finds other buyers who want something similar so they can form one group.
# Score = 60% product name + 25% location + 15% price closeness.

MIN_NAME_SIMILARITY = 0.5
MIN_SCORE = 0.55


def _words(value):
    return re.sub(r"[^a-z0-9 ]+", " ", str(value or "").lower()).split()


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def name_similarity(a, b):
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return 0.0
    overlap = len(set(wa) & set(wb)) / len(set(wa) | set(wb))
    spelling = difflib.SequenceMatcher(None, " ".join(wa), " ".join(wb)).ratio()
    return max(overlap, spelling)


def location_similarity(a, b):
    pa = [p.strip() for p in str(a or "").lower().split(",") if p.strip()]
    pb = [p.strip() for p in str(b or "").lower().split(",") if p.strip()]
    if not pa or not pb:
        return 0.0
    if pa[0] == pb[0]:
        return 1.0  # same city or town
    return 0.5 if set(pa) & set(pb) else 0.0  # same state


def price_similarity(a, b):
    a, b = _num(a), _num(b)
    if not a or not b:
        return 0.5  # unknown: neither helps nor hurts
    return 1 - min(1, abs(a - b) / max(a, b))


def _brief(key, post, score):
    return {
        "id": key, "uid": post.get("uid"), "author": post.get("author"),
        "product": post.get("product"), "location": post.get("location"),
        "targetPrice": post.get("targetPrice"), "category": post.get("category"),
        "score": round(score, 2),
    }


def find_matches(store, user, data):
    data = core.require_dict(data)
    _begin(store, user, "matches")

    base_id = None
    if data.get("postId"):
        base_id = core.key(data["postId"])
        post = _get_post(store, base_id)
        base = {"product": post.get("product"), "location": post.get("location"),
                "price": _num(post.get("targetPriceValue"))}
    else:
        if not data.get("product"):
            raise ValidationError("Send a postId or a product name.")
        base = {
            "product": core.text(data.get("product"), "Product name", min_len=2, max_len=80),
            "location": core.text(data.get("location"), "Location", max_len=80, required=False),
            "price": core.price(data["price"]) if data.get("price") else None,
        }

    buyers, suppliers = [], []
    recent = store.recent("posts", 300)
    for key, post in (recent.items() if isinstance(recent, dict) else []):
        if not isinstance(post, dict) or key == base_id or post.get("uid") == user["uid"]:
            continue
        name_score = name_similarity(base["product"], post.get("product"))
        if name_score < MIN_NAME_SIMILARITY:
            continue
        if post.get("type") == "Dealer":
            suppliers.append(_brief(key, post, name_score))
            continue
        score = (
            0.60 * name_score
            + 0.25 * location_similarity(base["location"], post.get("location"))
            + 0.15 * price_similarity(base["price"], post.get("targetPriceValue"))
        )
        if score >= MIN_SCORE:
            buyers.append((score, _brief(key, post, score), _num(post.get("targetPriceValue"))))

    buyers.sort(key=lambda item: item[0], reverse=True)
    suppliers.sort(key=lambda item: item["score"], reverse=True)
    top = buyers[:20]

    prices = [p for _, _, p in top if p]
    if base["price"]:
        prices.append(base["price"])
    places = Counter(
        str(b["location"] or "").split(",")[0].strip().title() for _, b, _ in top if b["location"]
    )
    return {
        "matches": [b for _, b, _ in top],
        "suppliers": suppliers[:10],
        "summary": {
            "groupSize": len(top) + 1,  # the matches plus you
            "averageTargetPrice": round(statistics.mean(prices)) if prices else None,
            "medianTargetPrice": round(statistics.median(prices)) if prices else None,
            "topLocations": [name for name, _ in places.most_common(3)],
        },
    }


def check_duplicates(store, user, data):
    """Before posting: are there already near-identical posts? Advice only, never blocks."""
    data = core.require_dict(data)
    _begin(store, user, "matches")
    clean = core.validate_post(data)
    found = []
    recent = store.recent("posts", 300)
    for key, post in (recent.items() if isinstance(recent, dict) else []):
        if not isinstance(post, dict) or post.get("type") == "Dealer":
            continue
        name = name_similarity(clean["product"], post.get("product"))
        score = (0.6 * name + 0.25 * location_similarity(clean["location"], post.get("location"))
                 + 0.15 * price_similarity(clean["price"], post.get("targetPriceValue")))
        if name >= 0.8 and score >= DUPLICATE_SCORE:
            found.append({**_brief(key, post, score), "yours": post.get("uid") == user["uid"]})
    found.sort(key=lambda m: m["score"], reverse=True)
    return {"possibleDuplicate": bool(found), "matches": found[:5]}


DUPLICATE_SCORE = 0.8

# Group buys.  groupBuys/{id}: public listing (with memberCount).  groupMembers/{id}/{uid}: who joined.


def _group(store, group_id):
    group = store.get(f"groupBuys/{group_id}")
    if not isinstance(group, dict):
        raise NotFound("That group buy no longer exists.")
    return group


def create_group(store, user, data):
    core.require_dict(data)
    _begin(store, user, "group")
    clean = core.validate_group(data)
    key, now = core.new_key(), core.now_ms()
    group = {
        "uid": user["uid"], "organizer": _display_name(store, user), "status": "open",
        "category": clean["category"], "product": clean["product"], "location": clean["location"],
        "details": clean["details"], "targetPrice": core.format_inr(clean["price"]),
        "targetPriceValue": clean["price"], "minMembers": clean["min"], "maxMembers": clean["max"],
        "memberCount": 1, "deadline": now + clean["days"] * 86_400_000, "created": now,
    }
    store.update({
        f"groupBuys/{key}": group,
        f"groupMembers/{key}/{user['uid']}": {"name": group["organizer"][:60], "joined": now},
        # one entry per person, so the page can answer "which groups am I in?" with ONE read
        # instead of one read per group. Nothing wrote this before, while the page read it.
        f"userGroups/{user['uid']}/{key}": True,
    })
    return {"id": key, **group}


def join_group(store, user, data):
    group_id = core.key(core.require_dict(data).get("id"), "Group")
    _begin(store, user, "join")
    group = _group(store, group_id)
    if group.get("status") != "open" or core.now_ms() > int(group.get("deadline") or 0):
        raise core.ApiError("This group buy is no longer open.", 409)
    member_path = f"groupMembers/{group_id}/{user['uid']}"
    my_name = _display_name(store, user)[:60]
    cap = int(group.get("maxMembers") or 1000)
    state = {}

    # 1. CLAIM THE MEMBERSHIP FIRST, atomically. "Have I already joined?" is answered by the
    # transaction that writes the row, never by a separate read: two simultaneous taps from the
    # same person would both pass a read, both take a seat and both write the same row - inflating
    # memberCount for ever, because leave_group can only give one of those seats back.
    def claim(current):
        state["already"] = bool(current)
        return current or {"name": my_name, "joined": core.now_ms()}

    store.transaction(member_path, claim)
    if state["already"]:
        raise core.ApiError("You have already joined this group buy.", 409)

    # 2. Then take a seat. If the count cannot be read, or the group is full, the claim above is
    # undone before the error is reported: no member row is left behind.
    def seat(current):  # atomic: the last seat can only be taken once
        current = current if isinstance(current, int) else 0
        state["full"] = current >= cap
        return current if state["full"] else current + 1

    try:
        count = store.transaction(f"groupBuys/{group_id}/memberCount", seat)
    except Exception:
        store.delete(member_path)  # undo the claim, then report the failure
        raise
    if state["full"]:
        store.delete(member_path)
        raise core.ApiError("This group buy is full.", 409)

    # 3. The membership is confirmed only here, so the index row is written only here. If the index
    # write fails, the seat and the member row are both given back: the three records agree.
    try:
        store.set(f"userGroups/{user['uid']}/{group_id}", True)
    except Exception:
        store.transaction(
            f"groupBuys/{group_id}/memberCount",
            lambda c: max(1, (c if isinstance(c, int) else 1) - 1),
        )
        store.delete(member_path)
        raise
    return {"joined": True, "memberCount": count, "ready": count >= int(group.get("minMembers") or 2)}


def leave_group(store, user, data):
    group_id = core.key(core.require_dict(data).get("id"), "Group")
    _begin(store, user, "join")
    group = _group(store, group_id)
    if group.get("uid") == user["uid"]:
        raise ValidationError("Organizers can't leave. Close the group buy instead.")
    state = {}

    def release(current):
        state["was"] = bool(current)
        return None

    store.transaction(f"groupMembers/{group_id}/{user['uid']}", release)
    if state["was"]:
        store.delete(f"userGroups/{user['uid']}/{group_id}")  # keep the index truthful
    count = group.get("memberCount") or 0
    if state["was"]:
        count = store.transaction(
            f"groupBuys/{group_id}/memberCount", lambda c: max(1, (c if isinstance(c, int) else 1) - 1))
    return {"joined": False, "memberCount": count}


def close_group(store, user, data):
    group_id = core.key(core.require_dict(data).get("id"), "Group")
    _begin(store, user, "edit")
    group = _group(store, group_id)
    if group.get("uid") != user["uid"]:
        raise Forbidden("Only the organizer can close this group buy.")
    if group.get("status") == "closed":
        return {"ok": True}  # already closed: keep the original closing time, write nothing
    store.update({f"groupBuys/{group_id}/status": "closed", f"groupBuys/{group_id}/closed": core.now_ms()})
    return {"ok": True}


def send_group_message(store, user, data):
    """Chat inside a group buy. Only people who joined can send (and read, see database rules)."""
    data = core.require_dict(data)
    group_id = core.key(data.get("id"), "Group")
    _begin(store, user, "gmessage")
    body = core.text(data.get("text"), "Message", max_len=1000, multiline=True)
    group = _group(store, group_id)
    member = store.get(f"groupMembers/{group_id}/{user['uid']}")
    if not member:
        raise Forbidden("Join this group to chat with its members.")
    if group.get("status") == "closed":
        raise core.ApiError("This group buy is closed, so the chat is read-only.", 409)
    name = member.get("name") if isinstance(member, dict) else ""
    key, now = core.new_key(), core.now_ms()
    store.set(f"groupChats/{group_id}/messages/{key}", {
        "from": user["uid"], "name": str(name or _display_name(store, user))[:60],
        "text": body, "created": now})
    return {"id": key, "created": now}
