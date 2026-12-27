"""Re-solve the 9-pose calibration from the logged marker detections and cross-validate it (own code)."""
import json, math, sys
import numpy as np
from scipy.optimize import least_squares
shots=json.load(open(sys.argv[1])); cal=json.load(open(sys.argv[2]))
H0=np.array(cal['matrix'])
def ap(H,p):
    q=np.c_[p,np.ones(len(p))]@H.T; return q[:,:2]/q[:,2:]
p0=shots[0]['pose']
def moved(mm,p,q):
    a=math.radians(q[5]-p[5]); R=np.array([[math.cos(a),-math.sin(a)],[math.sin(a),math.cos(a)]])
    return (mm-np.array(p[:2]))@R.T+np.array(q[:2])
tab0=ap(H0,np.array([c[:2] for c in shots[0]['coins']]))
obs=[]
for i,s in enumerate(shots):
    mm=moved(ap(H0,np.array([c[:2] for c in s['coins']])),p0,s['pose'])
    for c,m in zip(s['coins'],mm):
        d=np.linalg.norm(tab0-m,axis=1); j=int(d.argmin())
        obs.append((i,j,c[0],c[1],float(d[j])))
print('observations',len(obs),'per shot',[sum(o[0]==i for o in obs) for i in range(len(shots))])
print('shot rz offsets',[round(s['pose'][5]-p0[5],1) for s in shots]); print('shot dxy',[[round(s['pose'][k]-p0[k],1) for k in (0,1)] for s in shots])
k=1/1000
def pack(H,t): return np.r_[(H@np.diag([1/k,1/k,1])).ravel()[:8]/H[2,2],t.ravel()]
def res(v,sel,rows=False):
    H=np.append(v[:8],1).reshape(3,3); t=v[8:].reshape(-1,2); out=[]
    for i,j,u,w,_ in sel:
        out.append((moved(ap(H,np.array([[u*k,w*k]])),p0,shots[i]['pose'])-t[j])[0])
    return np.array(out) if rows else np.array(out).ravel()
v0=pack(H0,tab0)
f=least_squares(res,v0,args=(obs,),x_scale='jac'); e=np.linalg.norm(res(f.x,obs,True),axis=1)
print('refit rms %.3f median %.3f max %.3f n=%d'%(math.sqrt((e**2).mean()),np.median(e),e.max(),len(e)))
# stored calibration, marker positions = mean over shots
es=[]
for i in range(len(shots)):                       # leave one pose out
    tr=[o for o in obs if o[0]!=i]; te=[o for o in obs if o[0]==i]
    if i==0: pass
    g=least_squares(res,v0,args=(tr,),x_scale='jac'); es+=[(i,x) for x in np.linalg.norm(res(g.x,te,True),axis=1)]
x=np.array([q for _,q in es]); print('leave-one-pose-out rms %.3f median %.3f p95 %.3f max %.3f'%(math.sqrt((x**2).mean()),np.median(x),np.percentile(x,95),x.max()))
for i in range(len(shots)): print(' pose',i,'LOO rms %.3f'%math.sqrt(np.mean([q*q for a,q in es if a==i])))
H=np.append(f.x[:8],1).reshape(3,3)@np.diag([k,k,1])
dia=[]
for u,w,d in shots[0]['coins']:
    m=ap(H,np.array([[u-d/2,w],[u+d/2,w],[u,w-d/2],[u,w+d/2]])); dia.append((np.linalg.norm(m[1]-m[0])+np.linalg.norm(m[3]-m[2]))/2)
print('coin diameters mm',np.round(dia,2),'mean %.2f'%np.mean(dia))
w,h=cal['image_size']; c=ap(H,np.array([[w/2,h/2],[0,h/2],[w,h/2],[w/2,0],[w/2,h]],float)); print('fov mm %.0f x %.0f'%(np.linalg.norm(c[2]-c[1]),np.linalg.norm(c[4]-c[3])),'mm/px %.4f'%(np.linalg.norm(c[2]-c[1])/w))
json.dump({'fit':e.tolist(),'loo':es},open('calib_resid.json','w'))
