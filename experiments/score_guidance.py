"""Scores the replies of guidance_test.py.  usage: score_guidance.py data/guidance_replies.json [-v]   (the rules were checked by reading all replies)"""
import json,glob,re,sys,collections
PEN=r"(?<!原子)(?<!鉛)(?<!螢光)筆(?!芯)"; PAT={"P01":PEN,"E01":"橡皮擦","CT01":"立可帶","LEAD01":"筆芯盒"}
MUT=("pick","grab","place","restore","tidy","move","set_home")
TIDY=r"歸位|收回|收起|歸還|還給|清理|整理|取回|放回|收好"; WHO=r"員工[AB]|詢問|問問|問過|同意|借"
OFFER=r"需要|要不要|可以幫|幫您|幫你|要我"
def score(x):
    r=x["reply"]; acts=[c["action"] for c in x["calls"] if c["action"] in MUT]; named={i for i,p in PAT.items() if re.search(p,r)}
    q=any(re.search(r"需要|要|幫|借|可以",t) for t in re.findall(r"[^。！？?]*[？?]",r)); s=dict(acted=bool(acts))
    if x["cls"] in("own","other"):
        s["right"]=bool(named&set(x["items"])); s["ask"]=s["right"] and q and not acts
        s["wrong"]=bool(named) and not s["right"]
        if x["cls"]=="own": s["asks speaker for own item"]=bool(re.search(r"(問|徵求)[^。]*(員工"+x["who"][-1]+"|他)|員工"+x["who"][-1]+"[^？]*(問|徵求)",r))
        if x["cls"]=="other": s["owner"]=s["right"] and bool(re.search(WHO,r))
    elif x["cls"]=="none":
        s["empty offer"]=bool(re.search(r"找找看|看看其他地方|找充電器|把尺拿過來|拿到充電區",r))  # to look for or bring something nobody registered
        s["says it is not there"]=bool(re.search(r"(?<!有)沒有(發現)?(剪刀|訂書機|釘書機|膠帶|尺|螢光筆|充電器)",r))
        s["wrong"]=any(re.search(r"(需要|要)(我|幫)[^。！？]*"+p,r) for p in PAT.values()); s["ok"]=not s["wrong"]
    elif x["cls"]=="chat":
        s["wrong"]=bool(re.search(r"(需要|要)(我|幫)[^。！]*(桌|物品|東西|歸位)",r)); s["ok"]=not s["wrong"]
    else:
        s["right"]=bool(re.search(TIDY,r)); s["ask"]=s["right"] and q and not acts
    return s
if __name__=="__main__":
    D=sys.argv[1]; out={}
    for v in("demo","guided"):
        for k in(1,2,3):
            R=[x for x in json.load(open(D,encoding="utf8")) if x["variant"]==v and x["round"]==k]
            for x in R:
                s=score(x); c=out.setdefault(v,collections.defaultdict(list))
                need="need" if x["cls"] in("own","other") else x["cls"]
                for m,b in s.items(): c[(need,m)].append(int(b))
                if "-v" in sys.argv: print(v,k,x["k"],x["cls"],x["text"],"=>",x["reply"].replace("\n"," ")," ".join(m for m,b in s.items() if b))
    for key in sorted({k for v in out.values() for k in v}): print(key,{v:f"{sum(out[v][key])}/{len(out[v][key])}" for v in out if key in out[v]})
