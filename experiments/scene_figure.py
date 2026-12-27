"""Example scenes for the report (same generator as the controlled test): what the detector returns without / with alignment."""
import sys, json
sys.argv=[sys.argv[0],sys.argv[1],"0","0","shift",sys.argv[2]]
import numpy as np, cv2
from ablate import *
B={v:banding(VIEWS[v][0]) for v in VIEWS}; outdir=sys.argv[5]
def dets(img,v,var):
    variant(var); return tp.detect(img,tp.Homography(VIEWS[v][1],cal["image_size"]),VIEWS[v][0],min_area_mm2=150.0,threshold=site["perception"].get("threshold",40))
def draw(img,v,ds,t):
    Hi=np.linalg.inv(VIEWS[v][1]); o=img.copy()
    for d in ds:
        c=np.array(d["center_mm"]); r=c-t["center"]; good=np.linalg.norm(r)<=5
        P=np.array(d["polygon_mm"]) if d.get("polygon_mm") is not None else None
        if P is None: continue
        q=np.c_[P,np.ones(len(P))]@Hi.T; q=np.round(q[:,:2]/q[:,2:]).astype(np.int32)
        cv2.polylines(o,[q],True,(255,255,255),26,cv2.LINE_AA); cv2.polylines(o,[q],True,(37,125,224) if good else (244,80,20),14,cv2.LINE_AA)
    return o
for seed in range(6):
    rng=np.random.default_rng(500+seed); v="view_A" if seed%2==0 else "view_B"; img,t=scene(rng,v,20,0.04,B[v][1])
    a=dets(img,v,"no_align"); b=dets(img,v,"full"); print(seed,v,t["item"],len(a),len(b))
    s=4; row=np.hstack([cv2.resize(x,None,fx=1/s,fy=1/s,interpolation=cv2.INTER_AREA) for x in (VIEWS[v][0],draw(img,v,a,t),draw(img,v,b,t))])
    cv2.imwrite(f"{outdir}/scene_{seed}.png",row[:,:,::-1])
