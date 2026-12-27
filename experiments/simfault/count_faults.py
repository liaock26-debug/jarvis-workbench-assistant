import json,glob,collections
r=[x for p in glob.glob("out/r*.json") for x in json.load(open(p))] or json.load(open("../data/simfault_carries.json"))
print(len(r), collections.Counter(x["code"] for x in r), {x.get("why") for x in r if x.get("why")})
F=("none","nudged","slip once","slip twice","dropped","missing","taken","wrong item"); L=("off","verify","areas")
print("violations",sum(x.get("violations",0) for x in r),"not idle",sum(1 for x in r if x.get("idle") is False), "max sec", max(x.get("sec",0) for x in r))
for f in F:
    for l in L:
        q=[x for x in r if x["fault"]==f and x["level"]==l]
        print(f"{f:11}{l:7} n={len(q)} right={sum(bool(x.get('right')) for x in q)} delivered={sum(x.get('truth')=='target' for x in q)}", dict(collections.Counter(f"{x['code']}/{x.get('truth')}" for x in q)))
for l in L:
    q=[x for x in r if x["level"]==l]; print(l,"right",sum(bool(x.get("right")) for x in q),"of",len(q),"false done",sum(x["code"]=="DONE" and x.get("truth")!="target" for x in q))
