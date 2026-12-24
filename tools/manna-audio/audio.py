"""Finds where each verse starts and stops in Bob Souer's Berean Standard Bible recording (public domain, CC0,
openbible.com/audio), and cuts clips for Manna's chosen passages. Each clip is listened back to by a speech
recogniser and compared with the Bible text, so a wrong cut is caught."""
import difflib, json, os, re, subprocess, time, urllib.request
from collections import defaultdict
import numpy as np
from faster_whisper import WhisperModel

BASE = "https://openbible.com/audio/souer/"
OUT = "out"
shard, shards = int(os.environ.get("SHARD", 0)), int(os.environ.get("SHARDS", 1))
only = os.environ.get("ONLY", "").split()  # e.g. "19-23 19-94"
os.makedirs(OUT + "/clips", exist_ok=True); os.makedirs(OUT + "/times", exist_ok=True)

def fetch(url, path=None):
    err = None
    for i in range(5):
        try:
            r = urllib.request.Request(url, headers={"User-Agent": "manna-audio/1.0"})
            data = urllib.request.urlopen(r, timeout=120).read()
            if path: open(path, "wb").write(data)
            return data
        except Exception as e:
            err = e; time.sleep(4 * (i + 1))
    raise err

names = {}
for n in re.findall(r'href="(BSB_(\d\d)_\w+?_(\d{3})\w*\.mp3)"', fetch(BASE).decode("utf8", "ignore")):
    names.setdefault((int(n[1]), int(n[2])), n[0])
bible = json.load(open("BSB.json"))
text = {(b, c["chapter"]): [(v["verse"], v["text"]) for v in c["verses"]] for b, bk in enumerate(bible["books"], 1) for c in bk["chapters"]}
# Manna shows a psalm's title apart from verse 1, so verse 1 starts after the title is read
titles = json.load(open("tools/manna-audio/psalm_titles.json"))
titles = titles if isinstance(titles, dict) else {str(x.get("chapter")): x.get("title") for x in titles}
for c, title in titles.items():
    k = (19, int(c)); v, t = text[k][0]
    if title and t.startswith(title): text[k][0] = (v, t[len(title):].strip())
    elif title: print("title differs", c)
clips = defaultdict(list)
for k in open("tools/manna-audio/clips.txt").read().split():
    b, c, f, t = map(int, k.split("-"))
    if (f, t) not in clips[(b, c)]: clips[(b, c)].append((f, t))

chapters = [tuple(map(int, o.split("-"))) for o in only] if only else sorted(text)
# Spread by length so every machine gets a similar amount
chapters = sorted(chapters, key=lambda k: -sum(len(v[1]) for v in text[k]))[shard::shards]
model = WhisperModel("base.en", device="cpu", compute_type="int8", cpu_threads=os.cpu_count())
norm = lambda s: re.findall(r"[a-z0-9]+", s.lower().replace("’", "").replace("'", ""))
SR = 16000

def pcm(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32)

def hear(a):
    segs, _ = model.transcribe(a, language="en", beam_size=1, word_timestamps=True, condition_on_previous_text=False)
    return [(w, x.start, x.end) for s in segs for x in s.words for w in norm(x.word)]

def quiet(a, lo, hi):
    """The middle of the quietest quarter second between two times."""
    lo, hi = max(0, lo), min(len(a) / SR, hi)
    if hi - lo < 0.1: return (lo + hi) / 2
    n = int(0.02 * SR); seg = a[int(lo * SR):int(hi * SR)]
    e = np.array([np.sqrt(np.mean(seg[i:i + n] ** 2)) for i in range(0, max(1, len(seg) - n), n)])
    k = min(12, len(e)); s = np.convolve(e, np.ones(k) / k, "valid")
    return lo + (int(np.argmin(s)) + k / 2) * 0.02

times, report = defaultdict(dict), []
t0 = time.time(); secs = 0
for (b, c) in chapters:
    if (b, c) not in names: report.append({"missing": f"{b}-{c}"}); continue
    fetch(BASE + names[(b, c)], "ch.mp3"); a = pcm("ch.mp3"); secs += len(a) / SR
    heard = hear(a)
    want, at = [], []
    for i, (v, t) in enumerate(text[(b, c)]):
        for w in norm(t): want.append(w); at.append(i)
    m = difflib.SequenceMatcher(None, [h[0] for h in heard], want, autojunk=False)
    hit = {}
    for x, y, n in m.get_matching_blocks():
        for j in range(n): hit[y + j] = x + j
    groups = defaultdict(list)
    for j, i in enumerate(at): groups[i].append(j)
    rows = []
    for i in range(len(text[(b, c)])):
        idx = groups[i]; got = [j for j in idx if j in hit]
        rows.append(None if not idx or len(got) < max(1, 0.5 * len(idx)) else
                    [heard[hit[got[0]]][1] - 0.32 * (got[0] - idx[0]), heard[hit[got[-1]]][2] + 0.32 * (idx[-1] - got[-1])])
    cut = []
    for i, r in enumerate(rows):
        if not r: cut.append(None); continue
        p = rows[i - 1] if i else None; n = rows[i + 1] if i + 1 < len(rows) else None
        s = quiet(a, p[1] - 0.05, r[0] + 0.15) if p else quiet(a, r[0] - 0.5, r[0] + 0.45)
        e = quiet(a, r[1] - 0.05, n[0] + 0.15) if n else min(len(a) / SR, r[1] + 0.8)
        cut.append([round(max(s, r[0] - 1.2, 0), 2), round(min(e, r[1] + 1.0), 2)])
    # A verse the recogniser missed: if both neighbours are known, it is what lies between them
    for i in range(1, len(cut) - 1):
        if not cut[i] and groups[i] and cut[i - 1] and cut[i + 1]:
            gap = [round(cut[i - 1][1] - 0.1, 2), round(cut[i + 1][0] + 0.1, 2)]
            if 0.2 < (gap[1] - gap[0]) / len(groups[i]) < 0.8: cut[i] = gap
    for i, x in enumerate(cut):  # drop anything too long or short to be right
        if x and not 0.1 < (x[1] - x[0]) / len(groups[i]) < 1.3 + 3 / len(groups[i]): cut[i] = None
    T = {str(v): cut[i] for i, (v, t) in enumerate(text[(b, c)]) if cut[i]}
    times[b][str(c)] = T
    lost = [v for i, (v, t) in enumerate(text[(b, c)]) if norm(t) and not cut[i]]
    if lost: report.append({"no_time": f"{b}-{c}", "verses": lost})
    for f, t in clips.get((b, c), []):
        name = f"{b}-{c}-{f}-{t}"
        if str(f) not in T or str(t) not in T: report.append({"clip": name, "score": 0}); continue
        exp = [w for v, x in text[(b, c)] if f <= v <= t for w in norm(x)]
        best = None
        # Cut, listen back, and nudge the ends until it matches the text
        for ds, de in [(0, 0), (0, 0.35), (-0.35, 0), (0.35, 0), (0.7, 0), (-0.35, 0.35), (0.35, 0.35), (0, 0.7), (0, -0.3), (1.1, 0), (-0.8, 0)]:
            s, e = max(0, T[str(f)][0] + ds), min(len(a) / SR, T[str(t)][1] + de)
            got = [h[0] for h in hear(np.concatenate([np.zeros(SR // 3, np.float32), a[int(s * SR):int(e * SR)], np.zeros(SR // 2, np.float32)]))]
            score = difflib.SequenceMatcher(None, got, exp, autojunk=False).ratio(); ends = got[:1] == exp[:1] and got[-1:] == exp[-1:]
            rank = score + 0.05 * (got[:1] == exp[:1]) + 0.05 * (got[-1:] == exp[-1:]) + 0.05 * (len(got) == len(exp))
            if not best or rank > best[0] + 1e-6: best = (rank, s, e, score, ends, got)
            if score > 0.97 and ends: break
        _, s, e, score, ends, got = best; d = e - s
        T[str(f)][0], T[str(t)][1] = round(s, 2), round(e, 2)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{s}", "-t", f"{d}", "-i", "ch.mp3", "-ac", "1",
                        "-af", f"afade=t=in:d=0.05,afade=t=out:st={max(0, d - 0.12):.2f}:d=0.12,loudnorm=I=-17:TP=-1.5:LRA=11,aresample=44100",
                        "-c:a", "aac", "-b:a", "72k", "-movflags", "+faststart", f"{OUT}/clips/{name}.m4a"], check=True)
        report.append({"clip": name, "score": round(score, 3), "ends": ends, "secs": round(d, 1),
                       **({} if score > 0.93 and ends else {"heard": " ".join(got), "want": " ".join(exp)})})
    print(f"{b}-{c} {len(a) / SR:.0f}s  x{secs / (time.time() - t0):.1f}", flush=True)
for b, d in times.items(): json.dump(d, open(f"{OUT}/times/{b}.{shard}.json", "w"), separators=(",", ":"))
json.dump({"seconds": secs, "took": time.time() - t0, "rows": report}, open(f"{OUT}/report.{shard}.json", "w"))
