"""Controlled test of the arm's own detector (tm5_perception.detect) on the real empty-bench photos.
Items with the measured size/colour of our real ones are rendered at known positions; the sheet is moved and the
mains-light banding is given a new phase.  Same scenes for every variant."""
import sys, json, math, time
from pathlib import Path
R=Path(sys.argv[1]); seed=int(sys.argv[2]); budget=float(sys.argv[3]); mode=sys.argv[4]
sys.path[:0]=[str(R/"src/project_a_arm_node")]
import numpy as np, cv2; cv2.setNumThreads(1)
from project_a_arm_node import tm5_perception as tp
S=R/"deploy/lab_pc/site"; cal=json.load(open(S/"main_calibration.json")); site=json.load(open(S/"tm5_site.taught_20261220.json",encoding="utf8"))
ITEMS={"pen":(135,10.3,(48,56,56)),"eraser":(64,27.5,(84,113,142)),"tape":(80,26,(42,76,102)),"lead":(79,22,(54,68,67))}
VIEWS={}
for v,slots in (("view_A",["A1","A2","A3","A4"]),("view_B",["B1","B2","B3","B4"])):
    ref=tp.load_rgb_image(S/f"vision/{v}_reference.png"); H=tp.planar_motion(np.array(cal["matrix"]),cal["pose"],site["perception"]["looks"][v]["pose"])
    VIEWS[v]=(ref,H,slots)
FULL=(tp.flatten_flicker,tp.align_reference)
def variant(name):
    tp.flatten_flicker=(lambda i,r:i) if name=="no_flicker" else FULL[0]
    tp.align_reference=(lambda i,r:r) if name=="no_align" else FULL[1]
def banding(ref):
    g=ref.astype(np.float32).mean(2); lit=g>90; rows=np.nonzero(lit.sum(1)>800)[0]; m=np.array([np.median(g[r][lit[r]]) for r in rows]); k=401
    tr=np.convolve(np.pad(m,k//2,mode="edge"),np.ones(k)/k,"valid"); q=m/tr-1; q=q[200:-200]; f=np.abs(np.fft.rfft(q-q.mean())); per=len(q)/(f[2:].argmax()+2)
    return float(np.percentile(np.abs(q),95)),float(per)
def scene(rng,v,shift,amp,per):
    ref,H,slots=VIEWS[v]; Hi=np.linalg.inv(H); a=rng.uniform(0,2*math.pi); th=math.radians(rng.uniform(-1.5,1.5)) if shift else 0.0
    poly=np.array(site["areas"][slots[rng.integers(4)]]["polygon"]); mid=np.concatenate([site["areas"][s]["polygon"] for s in slots]).mean(0)
    c,s=math.cos(th),math.sin(th); T=np.array([[c,-s,0],[s,c,0],[0,0,1.]]); A=np.array([[1,0,mid[0]+shift*math.cos(a)],[0,1,mid[1]+shift*math.sin(a)],[0,0,1.]]); B=np.array([[1,0,-mid[0]],[0,1,-mid[1]],[0,0,1.]]); T=A@T@B
    h,w=ref.shape[:2]; img=cv2.warpPerspective(ref,Hi@T@H,(w,h),flags=cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE).astype(np.float32) if shift else ref.astype(np.float32)
    name=list(ITEMS)[rng.integers(4)]; L,W,col=ITEMS[name]; yaw=rng.uniform(-90,90); cc=poly.mean(0)+rng.uniform(-6,6,2); u=np.array([math.cos(math.radians(yaw)),math.sin(math.radians(yaw))]); n=np.array([-u[1],u[0]])
    ctr=(T@np.array([*cc,1]))[:2]
    def fill(center,grow):
        P=[center+sx*u*(L/2+grow)+sy*n*(W/2+grow) for sx,sy in((-1,-1),(1,-1),(1,1),(-1,1))]; q=np.c_[P,np.ones(4)]@Hi.T; m=np.zeros((h,w),np.float32); cv2.fillPoly(m,[np.round(q[:,:2]/q[:,2:]*16).astype(np.int32)],1.0,cv2.LINE_AA,4); return m
    px=1/0.1354; sh=cv2.GaussianBlur(fill(ctr+rng.uniform(-2,2,2),1.0),(0,0),2.0*px); img*=1-0.16*sh[...,None]
    m=cv2.GaussianBlur(fill(ctr,0.0),(0,0),1.5)[...,None]; body=np.array(col,np.float32)*(1+0.10*rng.standard_normal((h//24+1,w//24+1,1))); body=cv2.resize(body.astype(np.float32),(w,h),interpolation=cv2.INTER_LINEAR); img=img*(1-m)+body*m
    rows=1+amp*np.sin(2*math.pi*np.arange(h)/per+rng.uniform(0,2*math.pi)); img=img*rows[:,None,None]*rng.uniform(0.96,1.04)+rng.normal(0,2.0,img.shape).astype(np.float32)
    return np.clip(img,0,255).astype(np.uint8),dict(item=name,center=ctr.tolist(),L=L,W=W,yaw=yaw,view=v)
def judge(dets,t,H):
    ang=math.radians(t["yaw"]); u=np.array([math.cos(ang),math.sin(ang)]); n=np.array([-u[1],u[0]]); best=None; false=0
    for d in dets:
        r=np.array(d["center_mm"])-t["center"]
        if abs(r@u)<=t["L"]/2 and abs(r@n)<=t["W"]/2+3:
            if best is None or d["area_mm2"]>best["area_mm2"]: best=d
        else: false+=1
    if best is None: return dict(hit=0,false=false)
    yaw=best["yaw_deg"]; ae=None if yaw is None else abs(tp.angle_signed(2*(yaw-(t["yaw"]+90)))/2)
    return dict(hit=1,false=false,err=float(np.linalg.norm(np.array(best["center_mm"])-t["center"])),dw=best["width_mm"]-t["W"],dl=best["length_mm"]-t["L"],dyaw=ae)
if __name__=="__main__":
    B={v:banding(VIEWS[v][0]) for v in VIEWS}
    if seed==0: print("measured banding (95% amplitude, period px)",{k:(round(a,4),round(p)) for k,(a,p) in B.items()})
    amp0=0.04; t0=time.time(); rng=np.random.default_rng(1000+seed); out=[]; i=0
    conds=[("shift",s,amp0) for s in (0,5,10,20,40,57)] if mode=="shift" else [("flicker",0,a) for a in (0.0,0.02,0.04,0.06,0.08)]
    if mode=="flickerhi": conds=[("flicker",0,a) for a in (0.0,0.08,0.12,0.16,0.20)]
    while time.time()-t0<budget:
        for kind,s,a in conds:
            v="view_A" if rng.random()<.5 else "view_B"; img,t=scene(rng,v,s,a,B[v][1])
            for var in (("full","no_align") if kind=="shift" else ("full","no_flicker")):
                variant(var); 
                try: r=judge(tp.detect(img,tp.Homography(VIEWS[v][1],cal["image_size"]),VIEWS[v][0],min_area_mm2=site["perception"].get("min_area_mm2",150.0),threshold=site["perception"].get("threshold",40)),t,None)
                except ValueError as e: r=dict(hit=0,false=0,refused=1)
                out.append(dict(kind=kind,shift=s,amp=a,var=var,item=t["item"],**r))
        i+=1
    json.dump(out,open(f"abl_{mode}_{seed}.json","w")); print(mode,seed,"rounds",i,"backend",tp.BACKEND)
