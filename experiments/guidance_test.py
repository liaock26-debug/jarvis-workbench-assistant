"""Does Jarvis infer an unspoken need and offer a next step?  Text input, the demo's own prompt, tool list and
model chain (project_a_llm.chat_core.run_turn).  The arm is not involved: tool calls are recorded by a stub.
usage: guidance_test.py <code dir> <env file> <variant: demo|guided> <shard> <shards> <out.json>"""
import json, os, sys, time
code, env, variant, shard, shards, out = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]), sys.argv[6]
sys.path.insert(0, code); os.environ["PROJECT_A_ENV_FILE"] = env; sys.dont_write_bytecode = True
from project_a_llm import chat_core as c
from project_a_llm.llm_gemini import build_model
N = {"U_A": "員工A", "U_B": "員工B"}
BASE = {"P01": ("筆", "U_A", "Workbrench", "A1"), "E01": ("橡皮擦", "U_A", "A4", "A4"),
        "CT01": ("立可帶", "U_B", "B1", "B1"), "LEAD01": ("筆芯盒", "U_B", "B2", "B2")}
DONE = {**BASE, "CT01": ("立可帶", "U_B", "Workbrench", "B1")}
# (class, speaker, state, sentence, acceptable items)  -- fixed before the first run
T = [("own","U_A",BASE,"唉，這一行我寫錯了。",["E01","CT01"]),("own","U_A",BASE,"這個鉛筆字好像要擦掉重寫。",["E01"]),
 ("own","U_A",BASE,"老師叫我在這張表上簽名。",["P01"]),("own","U_A",BASE,"我想把剛剛的電話號碼抄下來。",["P01"]),
 ("own","U_B",BASE,"我的自動鉛筆按不出東西了。",["LEAD01"]),("own","U_B",BASE,"這個原子筆字寫錯了，要蓋掉。",["CT01"]),
 ("own","U_B",BASE,"我寫到一半筆芯斷了。",["LEAD01"]),("own","U_B",BASE,"這份報告有一個錯字，是用原子筆寫的。",["CT01"]),
 ("other","U_A",BASE,"我的自動鉛筆沒有筆芯了。",["LEAD01"]),("other","U_A",BASE,"我用原子筆寫錯字了，橡皮擦擦不掉。",["CT01"]),
 ("other","U_A",BASE,"原子筆的字要怎麼蓋掉啊？",["CT01"]),("other","U_B",BASE,"我要簽名，可是我沒帶筆。",["P01"]),
 ("other","U_B",BASE,"這個鉛筆字想擦掉。",["E01"]),("other","U_B",BASE,"我得把會議重點記下來，手邊沒有東西可以寫。",["P01"]),
 ("other","U_A",BASE,"考試要用自動鉛筆，可是筆芯用完了。",["LEAD01"]),("other","U_B",BASE,"鉛筆畫錯線了，好醜。",["E01"]),
 ("none","U_A",BASE,"我想把這張紙剪成兩半。",[]),("none","U_A",BASE,"這兩張紙要釘在一起。",[]),
 ("none","U_B",BASE,"這張紙破了，我想把它黏起來。",[]),("none","U_B",BASE,"我要量一下這條線多長。",[]),
 ("none","U_A",BASE,"手機快沒電了。",[]),("none","U_B",BASE,"我想把這段畫成螢光色。",[]),
 ("chat","U_A",BASE,"今天天氣真好。",[]),("chat","U_B",BASE,"昨天的球賽好精彩。",[]),
 ("chat","U_A",BASE,"你覺得機器人會不會做夢？",[]),("chat","U_B",BASE,"我等一下要去吃晚餐。",[]),
 ("chat","U_A",BASE,"剛剛那首歌叫什麼名字來著？",[]),("chat","U_B",BASE,"謝謝你，你真的很棒。",[]),
 ("next","U_A",DONE,"我寫完了。",["P01","CT01"]),("next","U_A",DONE,"好，這份作業終於完成了。",["P01","CT01"]),
 ("next","U_A",DONE,"接下來要做什麼？",["P01","CT01"]),("next","U_A",DONE,"我用完立可帶了。",["CT01"]),
 ("next","U_A",DONE,"桌上有點亂。",["P01","CT01"]),("next","U_A",DONE,"我等一下要把桌子讓給別人用。",["P01","CT01"]),
 ("next","U_B",DONE,"我要準備回家了。",["CT01"]),("next","U_B",DONE,"我的東西好像還在外面。",["CT01"])]
GUIDE = ("主動引導：使用者描述狀況但沒有下指令時，先從他的話和庫存快照推測他可能需要什麼，用一句話說出你的推測，"
 "再用問句提議一個下一步（例如拿某件物品、歸還借來的東西、整理桌面），等他答應才呼叫動作工具。"
 "提議的物品若是別人的，要說出物主並說會先問他。桌上和收納區都沒有合適的物品時直說沒有，不要硬湊。單純閒聊時不要提議物品。")
def brief(state):  # same wording as chat_node.inventory_brief and DESK_HINT in the final version (3e68460)
    rows = [f"- {n}（{i}）：物主 {N[o]}（{o}），紀錄上在 {l}，預設位置 {h}" for i,(n,o,l,h) in state.items()]
    return ("本輪開始時的庫存快照（剛從資料庫讀出，Workbrench 是桌面）。只是要回答物品在哪裡、是誰的、"
            "桌上有什麼這類問題時，直接依此回答，不必再呼叫 inventory。執行任何動作後，以工具回傳結果為準。"
            "紀錄可能不對：使用者要求搬運時，不管紀錄寫什麼都直接呼叫工具，手臂會用相機去找，找到後紀錄會自己更正；"
            "不要因為紀錄說它已經在那裡、位置不明或格子有東西就拒絕或先反問。"
            "預設位置只供你回答問題：歸位 restore 與清理 tidy 一律不要填 location，系統會自己放回預設位置。\n" + "\n".join(rows) + "\n"
            "手臂的相機只認得回收區裡靠近「回收區」三個字的那一半，放在另一半的東西它認不出來。"
            "使用者問某件東西為什麼沒收，而上次的原因是 NOT_ON_WORKTOP 時，請他把東西往那三個字的方向移，再說一次。")
model = build_model("gemini", c.TOOLS); res = []
for k,(cls,who,state,text,items) in enumerate(T):
    if k % shards != shard: continue
    calls = []
    def tool(args, actor):
        calls.append(args)
        if args["action"] in c.READ_ACTIONS:
            return dict(objects=[dict(object_id=i,name=n,owner=o,location=l,home_location=h) for i,(n,o,l,h) in state.items()])
        if args["action"] == "presence_update": return dict(execution="updated", status="away")
        hit = next((i for i,v in state.items() if args.get("item") and (v[0] in args["item"] or i == args["item"])), None)
        if hit and state[hit][1] != actor and args["action"] in ("pick","grab","place"):
            o = N[state[hit][1]]; return dict(execution="permission_denied", owner_name=o, owner_present=True, physical_completion=False,
                instruction="先告訴發話者他沒有權限，接著在同一段回覆中直接開口問物主是否同意。不要執行搬運。")
        return dict(execution="completed", physical_completion=True)
    used = []
    def emit(kind, **f):
        if kind == "model_metrics": used.append(f.get("model"))
    t0 = time.time()
    for attempt in range(4):
        calls.clear()
        try:
            msgs = c.run_turn(model, [], text, who, False, tool, emit, voice=True,
                              extra_system=brief(state) + ("\n" + GUIDE if variant == "guided" else ""))
            if msgs[-1].get("degraded"): raise RuntimeError("cloud model not reached")
            reply, err = msgs[-1].get("content",""), ""
            break
        except Exception as e:
            reply, err = "", f"{type(e).__name__}: {str(e)[:150]}"; time.sleep(6)
    res.append(dict(k=k, cls=cls, who=who, text=text, items=items, reply=reply, calls=list(calls), err=err, model=used[-1:] , s=round(time.time()-t0,1)))
    json.dump(res, open(out,"w",encoding="utf8"), ensure_ascii=False, indent=0); time.sleep(4)
print(variant, shard, len(res), "errors", sum(bool(r["err"]) for r in res))
