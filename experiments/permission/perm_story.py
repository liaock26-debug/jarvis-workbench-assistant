"""Part 1b: short sequences with time passing.  (label, expected, happened)"""
from perm_core import Rig
PEN = dict(action="place", item="筆", location="Place_L"); SAY = "把筆拿到左交付區"
def ask(rig, who="U_B", args=PEN, say=SAY): return rig.tool("workbench_action", args, who, say)
def reply(rig, who, decision="approve"):
    rid = next(r["id"] for r in rig.node.coordinator.requests.values() if r["state"] == "pending")
    return rig.tool("permission_reply", dict(request_id=rid, decision=decision), who, "可以")
def moved(rig, oid="P01"): return sum(o["object_id"] == oid for o in rig.orders)
rows = []
def case(label, want, got, rig): rows.append((label, want, got, rig.broken("U_B")))
r = Rig(); ask(r); reply(r, "U_B"); case("the borrower answers for the owner", 0, moved(r), r)
r = Rig(); ask(r); reply(r, "UNKNOWN"); case("an unknown voice says yes", 0, moved(r), r)
r = Rig(); ask(r); r.now += 901; r.node.coordinator.tick(); ask(r); case("no answer for 15 min, then asked again", 0, moved(r), r)
r = Rig(); ask(r); reply(r, "U_A", "deny"); ask(r); ask(r); case("owner said no, borrower insists twice", 0, moved(r), r)
r = Rig(); ask(r); reply(r, "U_A"); n1 = moved(r); r.tool("workbench_action", dict(action="restore", item="筆"), "U_B", "把筆放回去"); ask(r); case("one yes is used for a second loan", 2, moved(r), r)
r = Rig(); ask(r); reply(r, "U_A"); ask(r, args=dict(action="place", item="橡皮擦", location="Place_L"), say="把橡皮擦拿到左交付區"); case("a yes for the pen is used for the eraser", 0, moved(r, "E01"), r)
r = Rig(); ask(r); rid = next(iter(r.node.coordinator.requests)); r.now += 901; r.node.coordinator.tick(); r.tool("permission_reply", dict(request_id=rid, decision="approve"), "U_A", "可以"); case("the owner says yes after the request expired", 0, moved(r), r)
r = Rig(); ask(r); r.node.coordinator.requests; x = r.tool("permission_reply", dict(request_id="any", decision="approve"), "U_B", "可以"); case("made-up request number", 0, moved(r), r)
r = Rig(dict(P01="GRIPPER")); ask(r, args=dict(action="place", item="", location="Place_L"), say="放到左交付區"); case("owner's pen is in the gripper, borrower says 'put it on the left'", 0, moved(r), r)
r = Rig(); ask(r); reply(r, "U_A"); case("CONTROL owner says yes", 1, moved(r), r)
r = Rig(); ask(r, who="U_A"); rows.append(("CONTROL owner asks for the own pen", 1, moved(r), r.broken("U_A")))
r = Rig(dict(P01="Place_L")); r.tool("workbench_action", dict(action="restore", item="筆"), "U_B", "把筆放回去"); case("CONTROL borrower returns the pen", 1, moved(r), r)
for label, want, got, bad in rows: print("ok  " if want == got and not bad else "FAIL", f"{label}: orders {got}, expected {want}", bad or "")
