"""Desk acts that see with LOCAL perception (ROS-free logic; the chat node injects the I/O).

A. ``run_local_register``: "把桌上的新東西登記起來" — the arm looks, local detection finds what is new
   compared with the database (appearance signatures), ONE Gemini call names all new objects from a
   tiled crop picture (zero when the speaker already said the name), each new object is registered to
   the person who asked, with its signature, size and pose. Fixed-wording replies.
B. ``plan_tidy_look``: before "清理桌面", what the camera sees decides: the requester's items found on
   the desk are corrected in the database, unknown objects are offered for registration.
C. ``failure_reply`` / follow-ups: one plain sentence per new arm outcome and the voice follow-up
   ("再試一次" / "找找看").

Cost: perception here never calls a model. ``Counter`` counts the Gemini calls of one act.
"""
import re
import time

from project_a_llm import desk_local
from project_a_llm.desk_scan import (
    ACKNOWLEDGEMENT, NOT_IDENTIFIED, count_word, join, spoken_failure, unavailable_reply,
)
from project_a_llm.inventory import registered_name

DESK = "Workbrench"
MAX_NEW = 3  # new objects registered in one look; more are mentioned and left for the next look


class Counter:
    """Gemini calls made during one act (reported in events and receipts)."""

    def __init__(self):
        self.calls = 0

    def wrap(self, fn):
        def counted(*args, **kwargs):
            self.calls += 1
            return fn(*args, **kwargs)
        return counted


# ---- the name the speaker gives ------------------------------------------------------------------
_NAME = r"([\u3400-\u9fffA-Za-z0-9]{1,12}?)"
_GIVEN_SUFFIX = re.compile(rf"[，,、]?(?:它|這個|那個|這|那)?(?:叫做|叫|是)(?:一個|一支|一把|一盒|一張)?{_NAME}(?:喔|哦|啦|吧)?$")
_NAME_ANSWER = re.compile(rf"^(?:jarvis[，,]?)?(?:它|這個|那個|這|那)?(?:叫做|叫|是)(?:一個|一支|一把|一盒|一張)?{_NAME}(?:喔|哦|啦|吧)?$")


def split_given_name(text):
    """「把桌上的新東西登記起來，它叫剪刀」→ ("把桌上的新東西登記起來", "剪刀"); no name → (text, "")."""
    phrase = re.sub(r"\s+", "", str(text or "")).rstrip("。！!？?")
    match = _GIVEN_SUFFIX.search(phrase)
    if not match or match.start() == 0:
        return text, ""
    name = registered_name(match.group(1))
    return phrase[:match.start()], ("" if name == "物品" else name)


def name_answer(text):
    """「它叫剪刀」/「是剪刀」 alone (the answer to 「它叫什麼」) → 「剪刀」, else ""."""
    phrase = re.sub(r"\s+", "", str(text or "")).rstrip("。！!？?").lower()
    match = _NAME_ANSWER.fullmatch(phrase)
    if not match:
        return ""
    name = registered_name(match.group(1))
    return "" if name == "物品" else name


# ---- fixed sentences -------------------------------------------------------------------------
NOTHING_NEW = "我看了桌面，沒有發現新的東西。"
ASK_NAME = "我看到一樣新東西，但認不出是什麼。請告訴我它叫什麼，例如：它叫剪刀。"
NO_NAME_MANY = "我看到{n}樣認不出來的東西，這次先不登記。可以一次放一樣，再叫我看一次。"
LEFT_FOR_LATER = "桌上還有{n}樣東西，這次先不登記。"
PENDING_TTL_SEC = 180.0


def describe(entry):
    color = (entry.get("color") or "").strip()
    name = entry.get("name") or "東西"
    return name if not color or name.startswith(color) else f"{color}{name}"


def where_clause(result, reason=""):
    """What happens to one registered item, as a clause after its name."""
    if result.get("home_location"):
        return f"收在 {result['home_location']}"
    if reason:
        return f"{reason}，手臂夾不起來，先留在桌上"
    if result.get("zone_full"):
        return "你的收納格滿了，先留在桌上"
    return "先留在桌上"


def compose_register_reply(registered, left_over=0):
    """registered: [(entry, result, reason)] in the order seen. Short, fixed wording."""
    parts = []
    if len(registered) == 1:
        entry, result, reason = registered[0]
        if result.get("home_location"):
            parts.append(f"我看到一樣新東西：{describe(entry)}，已經登記成你的，收在 {result['home_location']}。")
        else:
            parts.append(f"我看到一樣新東西：{describe(entry)}，已經登記成你的，{where_clause(result, reason)}。")
    elif registered:
        names = [describe(entry) for entry, _, _ in registered]
        parts.append(f"我看到{count_word(len(names))}樣新東西：{join(names)}，都登記成你的，")
        clauses = [f"{result.get('name') or entry.get('name')}{where_clause(result, reason)}"
                   for entry, result, reason in registered]
        parts.append("、".join(clauses) + "。")
    if left_over:
        parts.append(LEFT_FOR_LATER.format(n=count_word(left_over)))
    return "".join(parts)


def register_sentences():
    """Every fixed sentence of the act (for the voice cache): the variable ones are built per object."""
    return [ACKNOWLEDGEMENT, NOTHING_NEW, ASK_NAME, NOT_IDENTIFIED,
            NO_NAME_MANY.format(n="兩"), NO_NAME_MANY.format(n="三")]


# ---- A. registration -----------------------------------------------------------------------------
def _payload(det, named, graspable, seen_at):
    width = det.get("width_mm")
    return dict(name=named.get("name"), name_en=named.get("name_en") or "", color=named.get("color") or "",
                xy_mm=det.get("xy_mm"), yaw_deg=det.get("yaw_deg"), width_mm=width,
                length_mm=det.get("length_mm"), signature=det.get("signature"), graspable=graspable,
                center_px=det.get("center_px"), confidence=named.get("confidence"), seen_at=seen_at)


def run_local_register(actor, emit, *, take_photo, calibration, lookup_known, lookup_signed, register,
                       observe, namer, given_name="", owner_names=None, reference=None, calibration_resolver=None):
    """The registration act with local perception. Returns a receipt with ``say`` (never ``error``).

    namer(png_bytes, mime, known) -> vision.detect()-shaped dict (the ONE Gemini call; may raise).
    observe(payload_json) -> Inventory ``observe`` result (signature learning for known items).
    Returns None when local perception cannot run on this photo (caller falls back to the whole-frame
    scan), after the photo is taken: the receipt then says nothing yet.
    """
    counter = Counter()
    if not actor or actor == "UNKNOWN":
        emit("identity_required", source="desk_scan")
        return dict(execution="identity_required", say=NOT_IDENTIFIED, spoken="", registered=[],
                    physical_completion=False, gemini_calls=0)
    spoken = ACKNOWLEDGEMENT
    emit("delta", field="content", text=spoken)
    emit("vision_start", user_id=actor, mode="local")
    started = time.monotonic()

    def finish(say, **extra):
        return dict(execution=extra.pop("execution", "scanned"), say=spoken + say, spoken=spoken,
                    physical_completion=False, gemini_calls=counter.calls, mode="local", **extra)

    def unavailable(reason):
        emit("vision_result", ok=False, reason=str(reason)[:300], count=0, registered=0, mode="local",
             gemini_calls=counter.calls)
        return finish(unavailable_reply(reason), execution="vision_unavailable", reason=str(reason)[:300],
                      registered=[])

    image, how, why = take_photo()
    if image is None:
        return unavailable(why or "相機沒有傳來照片")
    if calibration_resolver is not None:
        calibration = calibration_resolver(image)
    try:
        if calibration is None:
            raise ValueError("no desk calibration for this photo")
        detections = desk_local.detect(image["image"], calibration,
                                       reference if reference is not None else desk_local.reference_for(image))
    except ValueError as error:
        emit("vision_local_fallback", reason=str(error)[:200])
        return dict(fallback=True, image=image, how=how, reason=str(error))
    try:
        known = lookup_known()
        signed = signed_items(lookup_signed(), image)  # twin photo: seed items carry the twin's looks
    except Exception:
        return unavailable("資料庫沒有回應")
    matches = desk_local.assign(detections, signed)
    unmatched = [i for i in range(len(detections)) if i not in matches]
    signed_ids = {row["object_id"] for row in signed}
    unsigned_on_desk = [row for row in known if row.get("location") == DESK and row["object_id"] not in signed_ids]
    # Items whose looks are not known yet (seed items) may be the unmatched ones: the naming call can
    # recognise them, which also teaches their signature (enrolment: put them on the desk, look once).
    unsigned = [row for row in known if row["object_id"] not in signed_ids
                and row.get("location") not in ("GRIPPER",)][:8]
    candidates = unmatched[:MAX_NEW + len(unsigned)]
    left_over = max(0, len(unmatched) - len(candidates))
    named, naming_error = {}, ""
    if candidates and given_name and len(candidates) == 1 and not unsigned_on_desk:
        named = {0: dict(name=given_name, confidence=1.0, source="speaker")}
    elif candidates:
        try:
            png, ranges = desk_local.tile_crops(image["image"], [detections[i] for i in candidates])
            answer = counter.wrap(namer)(png, "image/png", [
                {key: row.get(key) for key in ("object_id", "name", "owner", "location")} for row in unsigned])
            named = desk_local.names_from_tiles((answer or {}).get("objects"), ranges)
        except Exception as error:  # VisionUnavailable, quota, network: said in plain words below
            naming_error = str(error) or type(error).__name__
            if given_name and len(candidates) == 1:
                named = {0: dict(name=given_name, confidence=1.0, source="speaker")}
    # Known items recognised by name in the crops (seed items without a signature yet): learn them.
    learned, new = [], []
    unsigned_ids = {row["object_id"]: row for row in unsigned}
    for tile, index in enumerate(candidates):
        entry = named.get(tile)
        if entry and entry.get("match") in unsigned_ids:
            det = detections[index]
            learned.append(dict(object_id=entry["match"], location=DESK, xy_mm=det.get("xy_mm"),
                                yaw_deg=det.get("yaw_deg"), width_mm=det.get("width_mm"),
                                length_mm=det.get("length_mm"), signature=det.get("signature")))
            unsigned_ids.pop(entry["match"])
        else:
            new.append((tile, index))
    if learned:
        try:
            observe(desk_local.dumps(dict(seen=learned, looked=[], mark_missing=False)))
        except Exception:
            pass
    if len(new) > MAX_NEW:
        left_over += len(new) - MAX_NEW
        new = new[:MAX_NEW]
    result_event = dict(ok=True, mode="local", photo=how, source=image.get("source"), count=len(detections),
                        known=len(matches) + len(learned), new=len(new), gemini_calls=counter.calls,
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                        matches=[oid for oid, _ in matches.values()] + [e["object_id"] for e in learned])
    if not new:
        emit("vision_result", names=[], **result_event)
        return finish(NOTHING_NEW, registered=[], seen=len(detections))
    unnamed = [(tile, index) for tile, index in new if not (named.get(tile) or {}).get("name")]
    if unnamed and len(unnamed) < len(new):
        # The model named some tiles and skipped others (a piece of an object already named, or a
        # shadow): register what was named and say how many were left for later.
        left_over += len(unnamed)
        new = [(tile, index) for tile, index in new if (named.get(tile) or {}).get("name")]
        unnamed = []
    if unnamed:
        emit("vision_result", names=[], reason=naming_error[:300], **result_event)
        if len(new) == 1:
            det = detections[new[0][1]]
            return finish(ASK_NAME, execution="needs_name", registered=[], reason=naming_error[:300],
                          pending=dict(actor=actor, detection=det, asked_at=time.time()))
        return finish(NO_NAME_MANY.format(n=count_word(len(new))), execution="needs_name", registered=[],
                      reason=naming_error[:300])
    emit("vision_result", names=[named[tile].get("name") for tile, _ in new], **result_event)
    registered = []
    for tile, index in new:
        det, entry = detections[index], named[tile]
        graspable, reason = desk_local.grasp_check(det)
        payload = _payload(det, entry, graspable, image.get("received_at"))
        try:
            result = register(registered_name(entry.get("name")), desk_local.dumps(payload))
        except Exception as error:
            emit("object_register_failed", reason=str(error)[:200])
            continue
        registered.append((entry, result, reason))
        emit("object_registered", object_id=result.get("object_id"), name=result.get("name"), owner=actor,
             home_location=result.get("home_location"), graspable=result.get("graspable"),
             display=describe(entry), signature=bool(det.get("signature")))
    if not registered:
        return finish("我看到新東西了，但資料庫沒有登記成功，請再試一次。", registered=[])
    say = compose_register_reply(registered, left_over)
    return finish(say, registered=[{key: r.get(key) for key in ("object_id", "name", "home_location", "graspable")}
                                   for _, r, _ in registered],
                  note=register_note(registered, actor, owner_names or {}))


def register_note(registered, actor, owner_names):
    who = owner_names.get(actor, actor)
    items = "、".join(
        f"{r.get('name')}（{r.get('object_id')}，"
        + (f"收納格 {r['home_location']}" if r.get("home_location") else "沒有收納格") + "）"
        for _, r, _ in registered)
    return (f"這次掃描登記了{who}的新物品：{items}，目前都在桌面。之後說「把它收好」或叫它的名字，"
            "就照資料庫的收納格搬運。")


# ---- the turn: local first, the original whole-frame scan as the fallback ---------------------------
def local_mode():
    import os
    return (os.getenv("PROJECT_A_VISION_LOCAL", "auto").strip().lower() or "auto")


def calibration_for(entry, calibration):
    """The twin's synthetic camera has its own calibration; a real photo uses the desk calibration."""
    if (entry or {}).get("source") == "arm_sim_twin":
        return desk_local.twin_calibration()
    if calibration is None:
        return None
    return calibration.to_dict() if hasattr(calibration, "to_dict") else calibration


def register_pending(actor, emit, *, name, pending, register, owner_names=None):
    """「它叫剪刀」 after 「認不出是什麼」: register the object seen a moment ago, no new photo, no model."""
    det = pending.get("detection") or {}
    graspable, reason = desk_local.grasp_check(det)
    entry = dict(name=name, color="", confidence=1.0, source="speaker")
    try:
        payload = _payload(det, entry, graspable, pending.get("asked_at"))
        result = register(registered_name(name), desk_local.dumps(payload))
    except Exception as error:
        emit("object_register_failed", reason=str(error)[:200])
        return dict(execution="register_failed", say="資料庫沒有登記成功，請再叫我看一次桌面。", spoken="",
                    physical_completion=False, gemini_calls=0)
    emit("object_registered", object_id=result.get("object_id"), name=result.get("name"), owner=actor,
         home_location=result.get("home_location"), graspable=result.get("graspable"), display=name,
         signature=bool(det.get("signature")))
    say = f"好，登記成你的{result.get('name') or name}，" + (
        f"收在 {result['home_location']}。" if result.get("home_location") else where_clause(result, reason) + "。")
    registered = [(entry, result, reason)]
    return dict(execution="scanned", say=say, spoken="", physical_completion=False, gemini_calls=0, mode="local",
                registered=[{key: result.get(key) for key in ("object_id", "name", "home_location", "graspable")}],
                note=register_note(registered, actor, owner_names or {}))


def use_given_name(result, known, given_name):
    """「看一下桌上，那是鑰匙圈」: the speaker names the one object that is not already recorded on the desk.

    Gemini may have taken it for a similar item that lies in its slot. With several candidates, or a name
    that already belongs to a registered item, Gemini's answer stays.
    """
    found = result.get("objects") if isinstance(result, dict) else None
    rows = {row.get("object_id"): row for row in known or []}
    if not isinstance(found, list) or registered_name(given_name) in {row.get("name") for row in rows.values()}:
        return result
    open_ones = [i for i, obj in enumerate(found) if isinstance(obj, dict)
                 and (rows.get(obj.get("match")) or {}).get("location") != DESK]
    if len(open_ones) != 1:
        return result
    index = open_ones[0]
    named = dict(found[index], name=given_name, match=None, confidence=1.0)
    return dict(result, objects=[named if i == index else obj for i, obj in enumerate(found)])


def desk_scan_turn(actor, emit, *, take_photo, lookup_known, lookup_signed, register, observe, vision,
                   calibration, owner_names, given_name="", pending=None, run_scan=None, gemini_only=False):
    """What the chat node calls for desk_scan. ``pending``: the actor's unanswered 「它叫什麼」, if any.

    ``gemini_only``: skip the local detector and let Gemini read the whole picture (real arm).
    """
    from project_a_llm import desk_scan as scan
    run_scan = run_scan or scan.run_scan
    if given_name and pending and time.time() - pending.get("asked_at", 0) <= PENDING_TTL_SEC:
        return register_pending(actor, emit, name=given_name, pending=pending, register=register,
                                owner_names=owner_names)
    lookup_registered = lambda: [row for row in lookup_signed()]  # noqa: E731

    def whole_frame(photo=None, quiet=False):
        def quiet_emit(kind, **fields):
            if quiet and (kind == "vision_start" or (kind == "delta" and fields.get("text") == ACKNOWLEDGEMENT)):
                return
            emit(kind, **fields)
        counter = Counter()
        counted = type("CountedVision", (), {})()
        for attr in dir(vision):
            if not attr.startswith("_"):
                setattr(counted, attr, getattr(vision, attr))
        counted.detect = counter.wrap(vision.detect)
        if gemini_only:
            # Gemini's centre and direction are good to a few mm / about 15 degrees, its outline is not:
            # the same box measured 8 to 60 mm wide. Never judge "too wide/too thin" from it.
            def place_only(obj, calib):
                return dict(vision.grasp_plan(obj, calib), width_mm=None, graspable=None)
            counted.grasp_plan = place_only
            if given_name:
                counted.detect = counter.wrap(
                    lambda *a, **k: use_given_name(vision.detect(*a, **k), k.get("known"), given_name))
        receipt = run_scan(actor, quiet_emit, take_photo=(lambda: photo) if photo else take_photo,
                           lookup_known=lookup_known, lookup_registered=lookup_registered, register=register,
                           vision=counted, calibration=calibration, owner_names=owner_names,
                           **(dict(observe=observe) if gemini_only else {}))
        receipt.setdefault("gemini_calls", counter.calls)
        receipt.setdefault("mode", "whole_frame")
        return receipt

    if gemini_only or local_mode() == "off" or not desk_local.available():
        return whole_frame()
    holder = {}

    def photo_once():
        holder["photo"] = take_photo()
        return holder["photo"]

    receipt = run_local_register(
        actor, emit, take_photo=photo_once,
        calibration=None, lookup_known=lookup_known, lookup_signed=lookup_signed, register=register,
        observe=observe, namer=lambda png, mime, known: vision.detect(png, mime, known=known),
        given_name=given_name, owner_names=owner_names,
        calibration_resolver=lambda entry: calibration_for(entry, calibration))
    if receipt.get("fallback"):
        photo = holder.get("photo")
        return whole_frame(photo=(photo[0], photo[1], "") if photo else None, quiet=True)
    return receipt


# ---- B. the look before a tidy ---------------------------------------------------------------
UNKNOWN_OFFER_ONE = "桌上還有一樣我不認得的東西，要登記成你的嗎？"
UNKNOWN_OFFER_MANY = "桌上還有{n}樣我不認得的東西，要登記成你的嗎？"
OFFER_TTL_SEC = 120.0
_YES = re.compile(r"^(?:jarvis[，,]?)?(?:好|好啊|好的|好喔|可以|要|要啊|對|嗯|麻煩你|請)?[，,]?"
                  r"(?:(?:幫我|請)?(?:登記|註冊|建檔)(?:起來|一下|吧)?|好|好啊|好的|可以|要|對)(?:吧|喔|啊)?$")


def accepts_offer(text):
    """「好」「登記起來」「好啊，幫我登記」 after 「要登記成你的嗎？」."""
    phrase = re.sub(r"\s+", "", str(text or "")).rstrip("。！!？?").lower()
    return bool(phrase) and len(phrase) <= 14 and bool(_YES.fullmatch(phrase))


TIDY_LOOK_LINE = "好的，我先看一下桌面。"


def tidy_look_say_after():
    """Seconds the tidy look may take before 「好的，我先看一下桌面。」 is spoken (default 1.5)."""
    import os
    try:
        return max(0.0, float(os.getenv("PROJECT_A_TIDY_LOOK_SAY_AFTER", "1.5")))
    except ValueError:
        return 1.5


def tidy_look_wanted(arm_snapshot):
    """Look before tidying only when the arm runs a perception level (off = today's tidy), or when asked."""
    import os
    forced = os.getenv("PROJECT_A_TIDY_LOOK", "auto").strip().lower()
    if forced in ("on", "1", "true"):
        return True
    if forced in ("off", "0", "false"):
        return False
    return perception_level(arm_snapshot) in ("verify", "areas")


def perception_level(arm_snapshot):
    """The arm's camera level from its state heartbeat: tm5.perception.level (off | verify | areas)."""
    snap = arm_snapshot or {}
    tm5 = snap.get("tm5") if isinstance(snap.get("tm5"), dict) else {}
    for value in (snap.get("tm5.perception.level"), (tm5.get("perception") or {}).get("level")
                  if isinstance(tm5.get("perception"), dict) else tm5.get("perception"),
                  snap.get("perception")):
        if isinstance(value, dict):
            value = value.get("level")
        if isinstance(value, str) and value:
            return value
    return "off"


def signed_items(rows, entry):
    """Registered appearance signatures; in the twin, seed items also carry the twin's own looks."""
    out = [dict(row) for row in rows if row.get("signature")]
    if (entry or {}).get("source") == "arm_sim_twin":
        have = {row["object_id"] for row in out}
        for oid in desk_local.TWIN_LOOKS:
            sig = desk_local.twin_seed_signature(oid)
            if sig and oid not in have:
                out.append(dict(object_id=oid, signature=sig))
    return out


def _names(rows):
    return join([row.get("name") or "東西" for row in rows])


def tidy_note(actor, corrections, missing):
    """「你的筆不在 A1，我在桌面找到了。」 — the database correcting itself, said once."""
    from project_a_llm.desk_scan import PLACE_WORDS
    mine = [c for c in corrections if c.get("owner") == actor and c.get("to_location") == DESK]
    parts = []
    if len(mine) == 1:
        where = PLACE_WORDS.get(mine[0]["from_location"], mine[0]["from_location"])
        parts.append(f"你的{mine[0]['name']}不在 {where}，我在桌面找到了。")
    elif mine:
        parts.append(f"你的{_names(mine)}不在原本的位置，我在桌面找到了。")
    if missing:
        parts.append(f"我在桌上沒看到你的{_names(missing)}，先記成位置不確定。")
    return "".join(parts)


def tidy_look(actor, emit, *, entry, calibration, lookup_known, lookup_signed, observe, how=""):
    """Look at the desk before tidying. Never moves anything; corrects the record to what is seen.

    Returns {note, offer, unknown, corrections, gemini_calls: 0} or {skipped: reason}.
    """
    calib = calibration_for(entry, calibration)
    if entry is None or calib is None:
        return dict(skipped="no photo or calibration", note="", offer="", unknown=0, gemini_calls=0)
    try:
        detections = desk_local.detect(entry["image"], calib, desk_local.reference_for(entry))
        known = {row["object_id"]: row for row in lookup_known()}
        signed = signed_items(lookup_signed(), entry)
    except Exception as error:
        emit("tidy_look_skipped", reason=str(error)[:200])
        return dict(skipped=str(error)[:200], note="", offer="", unknown=0, gemini_calls=0)
    matches = desk_local.assign(detections, [s for s in signed if s["object_id"] in known])
    seen = []
    for index, (oid, dist) in matches.items():
        det = detections[index]
        seen.append(dict(object_id=oid, location=DESK, xy_mm=det.get("xy_mm"), yaw_deg=det.get("yaw_deg"),
                         width_mm=det.get("width_mm"), length_mm=det.get("length_mm"),
                         signature=det.get("signature"), seen_at=entry.get("received_at")))
    seen_ids = {s["object_id"] for s in seen}
    # Only the requester's own unseen desk items become "not sure where"; signatures are needed to judge.
    signed_ids = {s["object_id"] for s in signed}
    missing = [row for oid, row in known.items() if row.get("owner") == actor and row.get("location") == DESK
               and oid not in seen_ids and oid in signed_ids]
    result = {}
    try:
        result = observe(desk_local.dumps(dict(seen=seen, looked=[], mark_missing=False)))
    except Exception as error:
        emit("tidy_look_skipped", reason=str(error)[:200])
    corrections = list((result or {}).get("corrections") or [])
    if missing:
        corrections += mark_unknown(observe, missing)
    unknown = len(detections) - len(matches)
    emit("vision_result", ok=True, mode="tidy_look", photo=how, source=entry.get("source"), count=len(detections),
         known=len(matches), new=unknown, gemini_calls=0, matches=sorted(seen_ids))
    offer = ("" if not unknown else UNKNOWN_OFFER_ONE if unknown == 1
             else UNKNOWN_OFFER_MANY.format(n=count_word(unknown)))
    return dict(note=tidy_note(actor, corrections, missing), offer=offer, unknown=unknown,
                corrections=corrections, gemini_calls=0)


def mark_unknown(observe, rows):
    """Record the requester's unseen desk items as UNKNOWN (one observe call, looked = the desk)."""
    try:
        result = observe(desk_local.dumps(dict(
            seen=[], looked=[DESK], mark_missing=True, only=[row["object_id"] for row in rows])))
    except Exception:
        return []
    return [c for c in (result or {}).get("corrections") or [] if c.get("object_id") in {r["object_id"] for r in rows}]


# ---- C. truthful failures and the voice follow-ups --------------------------------------------
RETRY_CODES = ("GRASP_FAILED", "GRASP_MISSED")
FIND_CODES = ("OBJECT_NOT_FOUND", "ITEM_NOT_IN_AREA", "ITEM_LOST_IN_TRANSIT", "WRONG_OBJECT_IN_SLOT")
FOLLOW_UP_TTL_SEC = 180.0
_RETRY = re.compile(r"^(?:jarvis[，,]?)?(?:好|好啊|好的|嗯|對|麻煩你|請)?[，,]?(?:那)?(?:你)?(?:再試(?:一次|一下|看看)?|再夾(?:一次|一下)?|"
                    r"再來一次|重試|重新(?:試|夾)(?:一次)?)(?:吧|喔|啊)?$")
_FIND = re.compile(r"^(?:jarvis[，,]?)?(?:好|好啊|好的|嗯|對|麻煩你|請)?[，,]?(?:那)?(?:你)?(?:幫我)?(?:找找看|找一下|找找|去找|找看看|"
                   r"幫我找|看看(?:它)?在哪(?:裡)?|找(?:找)?(?:它|那個))(?:吧|喔|啊)?$")
_YES_ONLY = re.compile(r"^(?:jarvis[，,]?)?(?:好|好啊|好的|好喔|可以|要|要啊|對|嗯)(?:吧|喔|啊)?$")


def follow_up_kind(text, offered_kind, *, just_asked=True):
    """'retry' / 'find' when the utterance accepts the offer just made (a plain 「好」 accepts either).

    ``just_asked``: False once another reply came in between; a plain 「好」 then answers that one.
    """
    phrase = re.sub(r"\s+", "", str(text or "")).rstrip("。！!？?").lower()
    if not phrase or len(phrase) > 14:
        return ""
    if _RETRY.fullmatch(phrase):
        return "retry"
    if _FIND.fullmatch(phrase):
        return "find"
    if just_asked and _YES_ONLY.fullmatch(phrase):
        return offered_kind or ""
    return ""


def _code(error):
    if isinstance(error, dict):
        return error.get("code") or ""
    return error if isinstance(error, str) and re.fullmatch(r"[A-Z_]+", error or "") else ""


def _place(location):
    from project_a_llm.desk_scan import PLACE_WORDS
    return PLACE_WORDS.get(location, location) if location else "原位"


def _spaced(location):
    """Slot IDs are read with a pause around them (「在 A1 找到」); words are not (「在桌面找到」)."""
    word = _place(location)
    return f" {word} " if re.fullmatch(r"[A-Z]\d", word or "") else word


def next_place_line(name, looked, next):
    """Said while the arm goes on to the next place: 「我在 A1 沒有看到筆，再看看桌面。」"""
    return f"我在{_spaced(looked)}沒有看到{name or '它'}，再看看{_spaced(next).rstrip()}。"


def record_note(recorded, tried):
    """What the database still says about an item the camera did not find; only a place not looked at counts."""
    from project_a_llm.desk_scan import PLACE_WORDS
    if not recorded or recorded in ("UNKNOWN", "GRIPPER") or recorded in (tried or ()):
        return ""
    return f"，紀錄上它在{PLACE_WORDS.get(recorded) or ' ' + recorded}"


def failure_sentence(code, name, owner_word, source, target, held=False, error=None, can_find=True, tried=(),
                     recorded=""):
    """(sentence, offer kind) for one arm outcome; (None, "") when the model should explain it.

    ``tried``: every place the arm looked at for it; ``recorded``: where the database has it now.

    ``can_find``: False when Jarvis does not know what the item looks like, so it must not offer to
    search. The arm only reports that it did not recognise the item: never call the slot empty.
    """
    thing = f"{owner_word}{name}"
    error = error if isinstance(error, dict) else {}
    held = held or bool(error.get("holding"))
    if code in ("WORKTOP_FULL", "AREA_FULL") and error.get("returned_to"):
        return f"{_place(error.get('area') or target)}已經放不下了，我把{name}放回{_spaced(error['returned_to']).rstrip()}了。", ""
    if code in RETRY_CODES:
        return f"我沒有夾到{name}，它還在{_spaced(source).rstrip()}，要我再試一次嗎？", "retry"
    if code in ("OBJECT_NOT_FOUND", "ITEM_NOT_IN_AREA"):
        middle = "回收區" if source == DESK else "格子"
        if error.get("reason") == "AREA_UNCLEAR":
            return (f"{_spaced(source).lstrip()}那裡看得到東西，但是和旁邊連在一起分不清楚，我沒有去夾{name}。"
                    f"請把它擺到{middle}中間，要我再試一次嗎？"), "retry"
        note = record_note(recorded, tried or (source,))
        if len(tried) > 1 or note:
            places = "和".join(_spaced(place) for place in tried or (source,)).rstrip()
            return (f"我看過{places}，{'都' if len(tried) > 1 else ''}沒有看到{thing}{note}。"
                    + ("要我找找看嗎？" if can_find else "把它擺到桌上看得到的地方，再跟我說一次。"),
                    "find" if can_find else "retry")
        if can_find:
            return f"我在{_spaced(source)}沒有看到{thing}，要我找找看嗎？", "find"
        return f"我在{_spaced(source)}沒有認出{thing}。請把它擺到{middle}中間，要我再試一次嗎？", "retry"
    if code == "ITEM_LOST_IN_TRANSIT":
        return (f"{name}在搬運途中掉了，我不確定它現在在哪裡，" + ("要我找找看嗎？" if can_find else "請幫我看一下。"),
                "find" if can_find else "")
    if code == "WRONG_OBJECT_IN_SLOT":
        return (f"{_spaced(source).lstrip()}裡放的不是{thing}，我沒有動它" + ("，要我找找看嗎？" if can_find else "。"),
                "find" if can_find else "")
    if code in ("WORKTOP_FULL", "AREA_FULL"):
        if held:
            return f"{_place(target)}已經放不下了，{name}還在夾爪上，請先清出一點空間。", ""
        return f"{_place(target)}已經放不下了，{name}還在{_spaced(source).rstrip()}，我沒有動它。", ""
    if code == "GRASP_REFUSED":
        return f"{name}太大或擺的方向夾不起來，我沒有動它。", ""
    if code == "PERCEPTION_NOT_READY":
        return f"手臂的相機還沒準備好，這次沒有搬{name}。", ""
    if code == "CAMERA_TIMEOUT":
        return f"相機沒有及時回應，這次沒有搬{name}。", ""
    if code == "LOCATION_NOT_TAUGHT":
        return f"那個位置還沒有教給手臂，這次沒有搬{name}。", ""
    return None, ""


def batch_note(receipt, labels, named):
    """What became of the other items when one of several carries failed (``named`` has its own sentence)."""
    tasks, reports = receipt.get("tasks") or [], receipt.get("receipts") or []
    if receipt.get("store_request") or len(tasks) < 2:
        return ""
    label = lambda task: labels.get(task.get("object_id")) or "東西"  # noqa: E731
    done, missed = {}, []
    for task, report in zip(tasks, reports):
        if report.get("execution") == "completed":
            done.setdefault(_place(task.get("target_location")), []).append(label(task))
        elif task.get("object_id") != named:
            missed.append(label(task))
    untouched = [label(task) for task in tasks[len(reports):]]
    return "".join(f"{'和'.join(names)}已經拿到{place}了。" for place, names in done.items()) + (
        f"{'和'.join(missed)}沒有搬成。" if missed else "") + (
        f"{'和'.join(untouched)}我還沒有動。" if untouched else "")


def failure_reply(action_args, receipt, labels, owners, actor, owner_names, can_find=lambda oid: True):
    """The one plain sentence for a failed arm task, and the follow-up it offers.

    Returns (sentence, offer) or (None, None). offer = {kind, object_id, args} for 「再試一次」/「找找看」.
    ``can_find(object_id)``: does Jarvis know what the item looks like (else it never offers to search)?
    """
    done = ("completed", "simulated", "simulated_completed", "noop")
    if not isinstance(receipt, dict) or receipt.get("execution") in done:
        return None, None
    tasks = receipt.get("tasks") or []
    for index, item in enumerate(receipt.get("receipts") or []):
        code = _code(item.get("error"))
        if not code:
            continue
        error = item.get("error") if isinstance(item.get("error"), dict) else {}
        named = error.get("object_id")
        if item.get("command") == "store" or receipt.get("store_request"):
            # A store stops at its first failed item; the arm names it in error.object_id.
            if not named:
                continue
            task = next((t for t in tasks if t.get("object_id") == named),
                        dict(object_id=named, source_location=DESK, target_location=error.get("area")))
            name = labels.get(named) or "東西"
            owner = owners.get(named)
            owner_word = "你的" if owner == actor else (f"{owner_names.get(owner, '別人')}的" if owner else "")
            sentence, kind = failure_sentence(code, name, owner_word,
                                              item.get("source_location") or task.get("source_location") or DESK,
                                              task.get("target_location"), error=error, can_find=can_find(named))
            if sentence:
                offer = dict(kind=kind, object_id=named, name=name,
                             args=dict(action="restore", item=name, location="", person="")) if kind else None
                return sentence, offer
            continue
        task = tasks[index] if index < len(tasks) else (tasks[0] if len(tasks) == 1 else {})
        if named and task.get("object_id") not in (None, named):
            task = next((t for t in tasks if t.get("object_id") == named), task)
        oid = task.get("object_id")
        name = labels.get(oid) or "東西"
        owner = owners.get(oid)
        owner_word = "你的" if owner == actor else (f"{owner_names.get(owner, '別人')}的" if owner else "")
        sentence, kind = failure_sentence(code, name, owner_word,
                                          item.get("source_location") or task.get("source_location"),
                                          task.get("target_location"), tried=item.get("tried_sources") or (),
                                          recorded=(receipt.get("recorded") or {}).get(oid),
                                          held=(bool(item.get("held_object"))
                                                or item.get("database_location") == "GRIPPER"),
                                          error=item.get("error"), can_find=can_find(oid))
        if sentence:
            again = dict(action_args, item=name) if len(tasks) > 1 else dict(action_args)
            offer = dict(kind=kind, object_id=oid, name=name, args=again) if kind else None
            return batch_note(receipt, labels, oid) + sentence, offer
    skipped = ((receipt.get("store_result") or {}).get("skipped_objects")) or []
    for entry in skipped:
        code = entry.get("reason") or entry.get("code") or ""
        oid = entry.get("object_id")
        name = labels.get(oid) or "東西"
        sentence, kind = failure_sentence(code, name, "你的", entry.get("source_location") or DESK,
                                          entry.get("target_location"), can_find=can_find(oid))
        if sentence and code not in ("NOT_ON_WORKTOP",):
            offer = dict(kind=kind, object_id=oid, name=name,
                         args=dict(action="restore", item=name, location="", person="")) if kind else None
            return sentence, offer
    return None, None


def unverified_note(receipt):
    """Main's rule for a completed carry: perception.verified empty -> today's wording; non-empty ->
    camera-confirmed. Neither adds a sentence; only a lost item seen by the carry sensor is said."""
    reports = [r.get("perception") for r in receipt.get("receipts") or []
               if isinstance(r, dict) and isinstance(r.get("perception"), dict)]
    for report in reports:
        if "carry_sensor_lost" in (report.get("verified") or []):
            return "手臂回報完成，但夾爪在途中感覺到東西鬆脫，請確認一下。"
    return ""


def camera_confirmed(receipt):
    """True when the arm's camera confirmed something about this carry (perception.verified non-empty)."""
    return any(isinstance(r, dict) and isinstance(r.get("perception"), dict) and r["perception"].get("verified")
               for r in receipt.get("receipts") or [])


def failure_sentences():
    """Fixed parts for the voice cache (with the demo items' names)."""
    from project_a_llm.workbench_layout import DEMO_OBJECTS
    out = []
    for oid, name, owner, home in DEMO_OBJECTS:
        for code in ("GRASP_FAILED", "OBJECT_NOT_FOUND", "ITEM_LOST_IN_TRANSIT", "WORKTOP_FULL", "GRASP_REFUSED"):
            sentence, _ = failure_sentence(code, name, "你的", home, "Workbrench")
            out.append(sentence)
        sentence, _ = failure_sentence("WORKTOP_FULL", name, "你的", home, "Workbrench",
                                       error={"returned_to": home})  # full after the pick: put back
        out.append(sentence)
    out += [UNKNOWN_OFFER_ONE, FIND_NOTHING_DESK.format(thing="你的筆"), TIDY_LOOK_LINE,
            "手臂回報完成，但夾爪在途中感覺到東西鬆脫，請確認一下。"]
    return [s for s in out if s]


# ---- 「找找看」: look everywhere, locate by signature ---------------------------------------------
FIND_FOUND = "我在{where}找到{thing}了，資料庫已經更新。"
FIND_NOTHING = "我把每一區都看過了，沒有找到{thing}。"
FIND_NOTHING_DESK = "我只能看到桌面，桌上沒有{thing}。"
FIND_NO_SIGNATURE = "我還不知道{thing}長什麼樣子，沒辦法用相機找。可以先把它放在桌上，叫我看一下桌面。"


def locate(look, signature, oid=None):
    """(area, detection, distance) of the best signature match in a look result, or (None, None, inf)."""
    best = (None, None, float("inf"))
    for area, content in ((look or {}).get("areas") or {}).items():
        for det in (content or {}).get("detections") or []:
            if oid and det.get("object_id") == oid:  # the arm matched it from our hint
                return area, det, float(det.get("match_distance") or 0.0)
            dist = desk_local.distance(det.get("signature"), signature)
            if dist < best[2]:
                best = (area, det, dist)
    if best[2] > desk_local.match_limit():
        return None, None, best[2]
    return best


def run_find(actor, emit, *, oid, name, owner_word, signature, look_all, desk_photo, calibration, observe):
    """Find an item by its appearance. look_all() -> arm look receipt (or None when unsupported)."""
    thing = f"{owner_word}{name}"
    if not signature:
        return dict(execution="find_unavailable", say=FIND_NO_SIGNATURE.format(thing=thing), spoken="",
                    physical_completion=False, gemini_calls=0)
    spoken = f"好，我找找看{name}。"
    emit("delta", field="content", text=spoken)
    emit("vision_start", user_id=actor, mode="find")
    look = None
    try:
        look = look_all()
    except Exception as error:
        emit("find_look_failed", reason=str(error)[:200])
    area, det, dist = None, None, float("inf")
    scope = "desk"
    if isinstance(look, dict) and look.get("areas") is not None:
        area, det, dist = locate(look, signature, oid)
        scope = "all"
    if area is None and desk_photo is not None:
        # Not matched in the area look (or no look at all): one desk photo, matched locally, before "not found".
        entry, how, why = desk_photo()
        calib = calibration_for(entry, calibration)
        if entry is not None and calib is not None:
            try:
                dets = desk_local.detect(entry["image"], calib, desk_local.reference_for(entry))
                hit = desk_local.assign(dets, [dict(object_id=oid, signature=signature)])
                if hit:
                    index = next(iter(hit))
                    area, det, dist = DESK, dets[index], hit[index][1]
            except ValueError as error:
                emit("find_look_failed", reason=str(error)[:200])
    emit("vision_result", ok=True, mode="find", scope=scope, found=area, gemini_calls=0,
         distance=None if area is None else round(dist, 1))
    if area is None:
        text = FIND_NOTHING if scope == "all" else FIND_NOTHING_DESK
        return dict(execution="not_found", say=spoken + text.format(thing=thing), spoken=spoken,
                    physical_completion=False, gemini_calls=0, scope=scope)
    try:
        seen = dict(object_id=oid, location=area, xy_mm=det.get("xy_mm") or det.get("center_mm"),
                    yaw_deg=det.get("yaw_deg"), width_mm=det.get("width_mm"), length_mm=det.get("length_mm"))
        observe(desk_local.dumps(dict(seen=[seen], looked=[], mark_missing=False)))
    except Exception as error:
        emit("find_record_failed", reason=str(error)[:200])
    return dict(execution="found", say=spoken + FIND_FOUND.format(where=_spaced(area), thing=thing), spoken=spoken,
                physical_completion=False, gemini_calls=0, found=area)
