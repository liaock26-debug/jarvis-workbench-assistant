"""Why are separate items joined?  Same 4-item photos, detector with and without the outline step, and drawn without light bands / without shadows."""
import sys, json, time
seed=int(sys.argv[2]); sys.argv=["x",sys.argv[1],str(seed),"0","slots"]
import multi_item as mi, ablate as ab
np,cv2,tp=ab.np,ab.cv2,ab.tp; full=tp.complete_outlines
B={v:ab.banding(ab.VIEWS[v][0]) for v in ab.VIEWS}; keys=list(ab.ITEMS); out=[]; t0=time.time(); k=0
def joined(dets,truth):
    n=0
    for d in dets:
        P=np.array(d["polygon_mm"],np.float32).reshape(-1,1,2); n+=sum(cv2.pointPolygonTest(P,tuple(map(float,t["center"])),False)>=0 for t in truth)>=2
    return int(n>0)
while time.time()-t0<62:
    rng=np.random.default_rng(7000+100*seed+k); v="view_A" if k%2 else "view_B"; mid=[np.array(ab.site["areas"][s]["polygon"]).mean(0) for s in ab.VIEWS[v][2]]; order=rng.permutation(4)
    for _ in range(300):
        items=[(keys[order[j]],mid[j]+rng.uniform(-6,6,2),float(rng.uniform(-90,90))) for j in range(4)]
        if min(mi.rect_gap(a,b) for i,a in enumerate(items) for b in items[:i])>=15: break
    row={}
    for name,amp,step in(("full",.04,1),("outline step off",.04,0),("no light bands drawn",0.,1)):
        img,truth=mi.draw(np.random.default_rng(k),v,items,amp,B[v][1]); tp.complete_outlines=full if step else (lambda i,c,r,d:d)
        dets=tp.detect(img,tp.Homography(ab.VIEWS[v][1],ab.cal["image_size"]),ab.VIEWS[v][0],min_area_mm2=ab.site["perception"].get("min_area_mm2",150.0),threshold=ab.site["perception"].get("threshold",40))
        s=mi.score(dets,truth); row[name]=dict(joined=joined(dets,truth),ok=sum(x["ok"] for x in s),false=len(dets)-len({x["det"] for x in s if x["det"] is not None}))
    out.append(row); k+=1
json.dump(out,open(f"why_{seed}.json","w"))
