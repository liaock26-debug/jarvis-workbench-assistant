"""Charts for the report: calibration residuals, detector ablation, voice. Reads data/, writes figs/*.pdf"""
import glob, json, os
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = os.path.dirname(os.path.abspath(__file__)); D = HERE + "/data/"; F = HERE + "/figs/"; os.makedirs(F, exist_ok=True)
INK, GRAY, GRID = "#191919", "#666666", "#e4e4e4"
C1, C2, C3 = "#257de0", "#f47230", "#00b894"
plt.rcParams.update({"font.family": "serif", "font.serif": ["Times New Roman"], "mathtext.fontset": "stix", "font.size": 8, "axes.edgecolor": "#999999",
                     "axes.linewidth": .6, "axes.labelcolor": INK, "text.color": INK, "xtick.color": INK, "ytick.color": INK,
                     "xtick.major.width": .6, "ytick.major.width": .6, "xtick.major.size": 2.5, "ytick.major.size": 0,
                     "axes.spines.top": False, "axes.spines.right": False, "legend.frameon": False, "legend.fontsize": 7.5,
                     "pdf.fonttype": 42, "savefig.bbox": "tight", "savefig.pad_inches": .02})


def load(mode):
    return [r for f in glob.glob(f"{D}abl_{mode}_*.json") for r in json.load(open(f))]


def usable(r):
    return bool(r["hit"]) and r["err"] <= 5 and abs(r["dw"]) <= 5


def series(rows, var, key):
    xs = sorted({r[key] for r in rows}); q = [[r for r in rows if r["var"] == var and r[key] == x] for x in xs]
    n = [len(g) for g in q]; p = np.array([np.mean([usable(r) for r in g]) for g in q])
    z = 1.0; se = [z * np.sqrt(a * (1 - a) / m) for a, m in zip(p, n)]           # one standard error
    return np.array(xs), 100 * p, 100 * np.array(se), [np.mean([r["false"] for r in g]) for g in q], n


# ---- calibration -------------------------------------------------------------------------------------------------
c = json.load(open(D + "calib_resid.json")); fit = np.array(c["fit"]).reshape(9, 5); loo = np.array([x for _, x in c["loo"]]).reshape(9, 5)
fig, ax = plt.subplots(figsize=(3.4, 1.75)); x = np.arange(1, 10)
for k, (d, col, lab, mk) in enumerate(((fit, C1, "fit to all nine poses", "o"), (loo, C2, "pose left out, then predicted", "s"))):
    off = (-.17, .17)[k]
    for j in range(5):
        ax.plot(x + off, d[:, j], mk, ms=3, mfc=col, mec="white", mew=.3, alpha=.75, ls="none")
    ax.hlines(np.sqrt((d ** 2).mean(1)), x + off - .14, x + off + .14, color=col, lw=1.6, label=f"{lab} (RMS {np.sqrt((d**2).mean()):.2f} mm)")
ax.set_xticks(x); ax.set_xlabel("camera pose"); ax.set_ylabel("coin position error (mm)"); ax.set_ylim(0, 1.2); ax.set_yticks([0, .25, .5, .75, 1.0])
ax.grid(axis="y", color=GRID, lw=.5); ax.set_axisbelow(True); ax.legend(loc="lower left", bbox_to_anchor=(0, .98), handlelength=1.2, borderaxespad=0)
fig.savefig(F + "calib_error.pdf"); plt.close(fig)

# ---- detector ablation -------------------------------------------------------------------------------------------
S, B = load("shift"), load("flickerhi"); out = {}
fig, axs = plt.subplots(1, 2, figsize=(7.1, 1.65), sharey=True); fig.subplots_adjust(wspace=.08)
for ax, rows, key, off, lab, scale in ((axs[0], S, "shift", "no_align", "alignment", 1), (axs[1], B, "amp", "no_flicker", "row correction", 100)):
    for var, col, name, mk in (("full", C1, "with " + lab, "o"), (off, C2, "without " + lab, "s")):
        xs, p, se, fa, n = series(rows, var, key); out[f"{key}/{var}"] = dict(x=[float(v) for v in xs], usable=p.round(1).tolist(), false_per_photo=np.round(fa, 2).tolist(), n=n)
        ax.errorbar(xs * scale, p, yerr=se, color=col, lw=1.6, marker=mk, ms=4.5, mec="white", mew=.6, elinewidth=.8, capsize=0, label=name, clip_on=False, zorder=3)
    ax.grid(axis="y", color=GRID, lw=.5); ax.set_axisbelow(True); ax.set_ylim(0, 104); ax.set_yticks([0, 25, 50, 75, 100])
    ax.legend(loc="lower left", handlelength=1.6)
axs[0].set_ylabel("usable detections (%)"); axs[0].set_xlabel("sheet moved by (mm)\n(a)"); axs[1].set_xlabel("banding between photo and empty photo (%)\n(b)")
axs[0].axvspan(45, 57, color="#f0f0f0", zorder=0, lw=0); axs[0].text(51, 38, "measured\non the last\nlab day", ha="center", va="bottom", fontsize=7, color=GRAY)
axs[1].axvspan(0, 15.4, color="#f0f0f0", zorder=0, lw=0); axs[1].text(4, 46, "range two real photos\nof ours can differ by", ha="center", va="bottom", fontsize=7, color=GRAY)
axs[0].set_xticks([0, 5, 10, 20, 40, 57]); axs[1].set_xticks([0, 8, 12, 16, 20])
fig.savefig(F + "ablation.pdf"); plt.close(fig)
json.dump(out, open(D + "ablation_summary.json", "w"), indent=1)

# ---- voice -------------------------------------------------------------------------------------------------------
fig, axs = plt.subplots(1, 2, figsize=(7.1, 1.75), gridspec_kw=dict(width_ratios=[1.3, 1], wspace=.5))
ax = axs[0]; cond = ["clean", "speaking\nrate ±10%", "speaker\nfar away", "babble\nat 6 dB", "Jarvis\ntalking"]
W = {"recognizer listens too": [89, 87, 81, 68, 26], "larger keyword list": [60, 54, 7, 31, 9], "original spotter": [44, 38, 5, 24, 6]}
x = np.arange(5)
for k, ((name, v), col) in enumerate(zip(W.items(), (C1, C2, C3))):
    b = ax.bar(x + (k - 1) * .27, v, .25, color=col, label=name, lw=0)
    for r, t in zip(b, v): ax.text(r.get_x() + r.get_width() / 2, t + 1.5, str(t), ha="center", va="bottom", fontsize=6.5, color=INK, bbox=dict(fc="white", ec="none", pad=.5) if 75 < t < 89 else None)
ax.axhline(89, color=GRAY, lw=.7, ls=(0, (4, 3)), zorder=0); ax.text(4.45, 91, "all 89 clips", ha="right", va="bottom", fontsize=7, color=GRAY)
ax.set_xticks(x, cond, fontsize=7.5); ax.tick_params(axis="x", length=0); ax.set_ylim(0, 100); ax.set_yticks([0, 25, 50, 75]); ax.set_ylabel("clips that woke Jarvis"); ax.set_xlabel("(a)", labelpad=1)
ax.grid(axis="y", color=GRID, lw=.5); ax.set_axisbelow(True); ax.legend(loc="lower center", bbox_to_anchor=(.5, 1.0), ncol=3, handlelength=.9, handleheight=.8, columnspacing=1.2, handletextpad=.4)
ax = axs[1]; rows = [("inventory question", 1.81, .47), ("chat", 2.76, .95), ("arm command, model", 4.22, 2.52)]
site = [2.9, 3.6, 4.9, 5.5]
for i, (n, a, b) in enumerate(rows):
    y = 3 - i; ax.plot([a, b], [y, y], color="#bbbbbb", lw=1.4, zorder=1)
    ax.plot(a, y, "s", color=C2, ms=5, mec="white", mew=.6, label="before our changes" if i == 0 else None); ax.plot(b, y, "o", color=C1, ms=5.5, mec="white", mew=.6, label="after" if i == 0 else None)
    ax.text(b - .14, y, f"{b:.2f}", ha="right", va="center", fontsize=7); ax.text(a + .14, y, f"{a:.2f}", ha="left", va="center", fontsize=7)
ax.plot(site, [0] * 4, "D", color=C3, ms=4.5, mec="white", mew=.6, label="lab, single turns", clip_on=False)
ax.set_yticks([3, 2, 1, 0], [r[0] for r in rows] + ["turns in our videos"]); ax.tick_params(axis="y", pad=8); ax.set_xlim(0, 6); ax.set_ylim(-.6, 3.5)
ax.set_xlabel("end of sentence to first sound (s)\n(b)"); ax.grid(axis="x", color=GRID, lw=.5); ax.set_axisbelow(True); ax.spines["left"].set_visible(False)
ax.legend(loc="lower center", bbox_to_anchor=(.32, 1.0), ncol=3, handlelength=.8, columnspacing=1.0, handletextpad=.3)
fig.savefig(F + "voice.pdf"); plt.close(fig)
print(json.dumps(out))
