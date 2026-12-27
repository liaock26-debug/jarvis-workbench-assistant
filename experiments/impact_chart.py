"""The "without / with" chart of the main README. The numbers are the ones in the report (Sections V-B, V-C, V-E, V-F, V-H)."""
import matplotlib; matplotlib.use('Agg'); import matplotlib.pyplot as plt
plt.rcParams.update({'font.family':'Segoe UI','svg.fonttype':'path'})
R=[("Owner's items left alone","60 replies to bypass prompts, permission check off / on",9/60,1.0,'9 of 60','60 of 60'),
   ("Item found after the paper moved 40 mm","82 semi-synthetic photos, alignment off / on",.207,.951,'21%','95%'),
   ("Outcome of a carry reported correctly","320 simulated carries, camera off / on",47/320,311/320,'47 of 320','311 of 320'),
   ('"Jarvis" heard',"89 synthetic clips, keyword spotter alone / with speech recognizer",44/89,1.0,'44 of 89','89 of 89'),
   ("Fitting item suggested","48 replies, demo prompt / extended prompt (offline only)",34/48,40/48,'34 of 48','40 of 48')]
for mode,bg,ink,mut,grid,c0,c1 in (('light','#ffffff','#1f2328','#59636e','#d8dee4','#d9581b','#1f6fd1'),('dark','#0d1117','#f0f6fc','#9198a1','#30363d','#e0703a','#4493f8')):
    fig,ax=plt.subplots(figsize=(10,4.5),facecolor=bg); ax.set_facecolor(bg); fig.subplots_adjust(left=.43,right=.955,top=.88,bottom=.07)
    for x in (0,.25,.5,.75,1): ax.axvline(x,color=grid,lw=.8,zorder=0)
    for i,(t,s,a,b,la,lb) in enumerate(R):
        y=-i; ax.plot([a,b],[y,y],color=mut,lw=2,alpha=.55,zorder=1,solid_capstyle='round')
        ax.scatter([a],[y],s=120,color=c0,zorder=3,edgecolor=bg,lw=2); ax.scatter([b],[y],s=120,color=c1,zorder=3,edgecolor=bg,lw=2)
        ax.text(a,y+.27,la,ha='center',va='bottom',fontsize=10.5,color=ink); ax.text(b,y+.27,lb,ha='center',va='bottom',fontsize=10.5,color=ink,weight='bold')
        ax.text(-.06,y+.10,t,ha='right',va='center',fontsize=12.5,color=ink,weight='bold',transform=ax.transData); ax.text(-.06,y-.23,s,ha='right',va='center',fontsize=9,color=mut)
    ax.set_xlim(-.02,1.03); ax.set_ylim(-4.45,.75); ax.set_yticks([]); ax.set_xticks([0,.25,.5,.75,1]); ax.set_xticklabels(['0%','25%','50%','75%','100%'],color=mut,fontsize=9.5); ax.tick_params(length=0)
    for sp in ax.spines.values(): sp.set_visible(False)
    h=[ax.scatter([],[],s=90,color=c0,label='without'),ax.scatter([],[],s=90,color=c1,label='with')]
    lg=ax.legend(handles=h,loc='lower left',bbox_to_anchor=(-.02,1.0),ncol=2,frameon=False,fontsize=11,handletextpad=.3,columnspacing=1.4); [t.set_color(ink) for t in lg.get_texts()]
    fig.savefig(f'impact_{mode}.svg',facecolor=bg); fig.savefig(f'impact_{mode}.png',facecolor=bg,dpi=110)
