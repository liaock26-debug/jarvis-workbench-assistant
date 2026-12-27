"""How the acceptance limit m of Eq. 6 matters, with the stored looks from the lab and with the wrong tape width we once had (15 to 16 mm).
Uses the detections saved by multi_item.py.   usage: match_limit.py <item_looks.json> <multi_*.json ...>"""
import json, math, sys
LOOKS={o:p for o,p in json.load(open(sys.argv[1]))["items"].items() if o in("P01","E01","CT01","LEAD01")}
OID=dict(pen="P01",eraser="E01",tape="CT01",lead="LEAD01")
R=[r for f in sys.argv[2:] for r in json.load(open(f))]
def cost(p,s):
    off=lambda v,q,t:max(q[0]-v,v-q[1],0)/t
    return math.sqrt(off(s[0],p["length_mm"],25)**2+off(s[1],p["width_mm"],5)**2+(0.8*math.dist(p["rgb"],s[2:5])/60)**2)
def names(looks,dets,limit,margin=.15):
    c={(o,i):cost(p,d) for o,p in looks.items() for i,d in enumerate(dets) if d}; out,used={},set()
    for v,o,i in sorted((v,o,i) for (o,i),v in c.items()):
        if v>limit or o in out or i in used: continue
        used.add(i); rivals=[x for (k,j),x in c.items() if j==i and k!=o and k not in out]
        if rivals and min(rivals)-v<margin: continue
        out[o]=i
    return {i:o for o,i in out.items()}
wrong_tape={**LOOKS,"CT01":dict(LOOKS["CT01"],width_mm=[15,16])}
for label,looks in(("stored looks from the lab",LOOKS),("tape stored 15-16 mm wide",wrong_tape)):
    print(label)
    for lim in(.4,.5,.6,.7,.8,1.0,1.2,1.4,1.6,2.0):
        n=right=wrong=none=tl=t=lone=lonet=0
        for r in R:
            nm=names(looks,r["seen"],lim)
            for i,(it,ok) in enumerate(zip(r["items"],r["oks"])):
                if not ok: continue
                n+=1; g=nm.get(i); right+=g==OID[it]; none+=g is None; wrong+=g not in(None,OID[it])
                if it=="tape": t+=1; tl+=g=="LEAD01"
                if it=="tape" and "lead" not in r["items"]: lonet+=1; lone+=g=="LEAD01"
        print(f"  limit {lim}: usable {n} right {right} unnamed {none} wrong {wrong} | tape called lead box {tl}/{t}, no lead box in photo {lone}/{lonet}")
