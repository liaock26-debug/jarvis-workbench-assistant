"""Every fixed sentence Jarvis can say, so the online voice can fetch them ahead of time.

The list is built from the real reply builders where they can be called (template replies,
desk-scan phrases) and from the fixed wording of the voice loop and the coordinator. A sentence
missing here is not an error: it is fetched live the first time and then stays in the disk cache.
"""
from itertools import combinations

from project_a_llm.workbench_layout import DEMO_OBJECTS, DEMO_USERS

TARGETS = ("Workbrench", "Place_L", "Place_R")
VOICE_LOOP = (
    "語音喚醒已開啟。", "連續對話已開啟，請直接說話。", "怎麼了？", "好，繼續。",
    "好，放棄這次搬運，把東西放回去。", "好，我停下來了。", "好，停下來了。說「繼續」或「放棄」。",
    "手臂正在動作，完成後我馬上處理你剛剛說的。", "手臂正在搬運，我會等完成回報。",
    "我正在查詢資料，請稍等。", "我還在處理，請稍等一下。", "我還在忙，請等一下再說一次。",
    "好的，我回到待機。", "這次處理失敗，請看畫面的錯誤訊息。",
    "我還不認得你的聲音，所以不能幫你操作手臂。請已註冊的使用者再說一次。",
    # Opening words of a model answer, spoken at once while the rest of the sentence is synthesised.
    "好的，", "好，", "沒問題，", "收到，", "了解，", "可以，", "當然，",
)


def _users():
    return {uid: name for uid, name, *_ in DEMO_USERS}


def _template_sentences():
    from project_a_llm.chat_core import template_reply
    labels = {oid: name for oid, name, *_ in DEMO_OBJECTS}
    out = []
    by_owner = {}
    for oid, name, owner, home in DEMO_OBJECTS:
        by_owner.setdefault(owner, []).append((oid, name, home))
        out += [f"好的，我現在去拿{name}。", f"好的，我把{name}放回去。"]
        out += [f"好的，我把{name}放到 {slot}。" for slot in ("A1", "A2", "A3", "A4", "B1", "B2", "B3", "B4")]
        for target in TARGETS:
            out.append(template_reply(dict(action="place"), dict(
                execution="simulated_completed", spoken="", labels=labels,
                tasks=[dict(object_id=oid, target_location=target)])))
        for slot in (home, "A3"):
            out.append(template_reply(dict(action="restore"), dict(
                execution="simulated_completed", spoken="", labels=labels,
                tasks=[dict(object_id=oid, target_location=slot)])))
    out += ["好的，我來整理桌面。"] + [f"好的，我現在處理這{n}樣東西。" for n in (2, 3, 4)]
    for items in by_owner.values():
        for size in (1, 2):
            for group in combinations(items, size):
                tasks = [dict(object_id=oid, target_location=home) for oid, _, home in group]
                out.append(template_reply(dict(action="tidy"), dict(
                    execution="simulated_completed", spoken="", labels=labels, tasks=tasks)))
                out.append(template_reply(dict(action="place"), dict(
                    execution="simulated_completed", spoken="", labels=labels,
                    tasks=[dict(object_id=oid, target_location="Workbrench") for oid, *_ in group])))
    return [text for text in out if text]


def _coordinator_sentences():
    users, out = _users(), []
    for oid, items, owner_id, _ in DEMO_OBJECTS:
        owner = users.get(owner_id, owner_id)
        for requester_id, requester in users.items():
            if requester_id == owner_id:
                continue
            out += [
                f"{items}是{owner}的，你沒有權限直接拿。{owner}，{requester}想借你的{items}，可以嗎？",
                f"{items}是{owner}的，你沒有權限直接拿。{owner}現在不在現場，我也暫時聯絡不上他，請稍後再試。",
                f"{items}是{owner}的，你沒有權限直接拿。{owner}現在不在現場，我已經傳訊息問他了，他回覆後我會馬上通知你。",
                f"{owner}沒有回應，我改傳訊息問他，{requester}請稍等。",
                f"{owner}沒有回應，我也暫時聯絡不上他，{requester}請稍後再試。",
                f"{requester}，{owner}一直沒有回覆借用{items}的請求，這次先取消。",
                f"{requester}，{owner}回覆說不方便出借{items}。",
                f"{requester}，{owner}回覆同意了，我現在幫你拿{items}。",
                f"{owner}已同意出借{items}，但我正在忙，請{requester}等一下再說一次。",
                f"{requester}，{items}已經幫你拿好了，用完記得還給{owner}。",
                f"好的，我會告訴{requester}這次不方便出借{items}。",
            ]
    return out


def _desk_scan_sentences():
    from project_a_llm import desk_scan
    phrases = [phrase for _, phrase in desk_scan.SPOKEN_FAILURES] + ["相機或辨識服務出了問題"]
    return [desk_scan.ACKNOWLEDGEMENT, desk_scan.NOT_IDENTIFIED] + [desk_scan.unavailable_reply(p) for p in phrases]


def _desk_act_sentences():
    """Desk look / registration / pickup-failure wording (vision-flow's desk_act builders)."""
    from project_a_llm import desk_act
    return list(desk_act.register_sentences()) + list(desk_act.failure_sentences())


def fixed_sentences():
    """All known fixed sentences (whole replies; the TTS layer splits them into sentences)."""
    out = list(VOICE_LOOP)
    for source in (_template_sentences, _coordinator_sentences, _desk_scan_sentences, _desk_act_sentences):
        try:
            out += source()
        except Exception:  # one broken source must not stop the rest from being pre-made
            pass
    return list(dict.fromkeys(out))
