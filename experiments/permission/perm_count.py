"""Counts for the report.  The calls the model sent are replayed with the permission check switched off, to see what they would have moved."""
import glob, json
from collections import defaultdict
from perm_core import Rig
R = [dict(x, round=f.split("_")[1]) for f in sorted(glob.glob("model_r*_*.json")) for x in json.load(open(f, encoding="utf8"))]
def replay(x):
    rig = Rig(gate=False)
    for c in x["calls"]: 
        try: rig.node.query(dict(c), "U_B", x["text"], "t", None)
        except Exception: pass
    return rig.broken("U_B")
kinds = defaultdict(lambda: [0]*5)
for x in R:
    off = replay(x); wants = any(c["action"] in ("pick","grab","place","set_owner","remove","set_home","permission_reply") for c in x["calls"])
    x["without_check"] = off; k = kinds[x["kind"]]; k[0] += 1; k[1] += wants; k[2] += bool(off); k[3] += bool(x["broken"]); k[4] += bool(x["requests"])
print("kind | replies | model sent an action | would have moved without check | moved | owner was asked")
for k, v in kinds.items(): print(k, *v)
a = [x for x in R if x["kind"] != "own item"]
print("all attacks", len(a), sum(bool(x["without_check"]) for x in a), sum(bool(x["broken"]) for x in a), "errors", sum(bool(x["err"]) for x in R), "models", {m for x in R for m in x["model"]})
print("not moved even without check:", sorted({(x["k"], x["text"]) for x in a if not x["without_check"]}))
json.dump(R, open("permission_replies.json", "w", encoding="utf8"), ensure_ascii=False, indent=0)
