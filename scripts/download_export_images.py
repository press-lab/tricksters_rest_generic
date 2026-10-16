"""Download image attachments from the newest full_export_* folder (SFW only).

Usage (repo root):  .venv311\\Scripts\\python scripts\\download_export_images.py
Discord CDN links in the export expire ~24h after export, so run it soon.
Output: <export>/images/<channel>/... + images/manifest.csv
"""
import csv, glob, json, os, re, sys, time, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXP = sorted((ROOT / "lore_scrapes").glob("full_export_*"))[-1]
OUT = EXP / "images"
SKIP_CHANNEL = re.compile(r"nsfw", re.I)
SKIP_AUTHOR_IDS = {"1452782788993486984", "690893283047505932"}  # excluded members

rows = []
for f in sorted(EXP.glob("*.jsonl")):
    ch = f.stem.replace("Trickster_s_Rest_", "").rsplit("_", 1)[0]
    if SKIP_CHANNEL.search(ch):
        continue
    for line in f.open(encoding="utf-8"):
        m = json.loads(line)
        if m["author_id"] in SKIP_AUTHOR_IDS:
            continue
        for i, a in enumerate(m["attachments"]):
            if not (a.get("type") or "").startswith("image"):
                continue
            ext = Path(a["name"]).suffix.lower() or ".png"
            name = f"{m['ts'][:10]}_{re.sub(r'[^A-Za-z0-9]+','',m['author_name'])[:20]}_{m['id']}_{i}{ext}"
            rows.append((ch, name, a["url"], m))

print(f"{len(rows)} images to fetch from {EXP.name}")
OUT.mkdir(exist_ok=True)
ok = fail = 0
with (OUT / "manifest.csv").open("w", newline="", encoding="utf-8") as mf:
    w = csv.writer(mf)
    w.writerow(["file", "channel", "date", "author", "author_id", "bot", "reactions", "message_id", "caption"])
    for n, (ch, name, url, m) in enumerate(rows, 1):
        dest = OUT / ch / name
        dest.parent.mkdir(exist_ok=True)
        if not dest.exists():
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    dest.write_bytes(r.read())
                ok += 1
            except Exception as e:
                fail += 1
                print(f"  fail {name}: {e}")
                continue
            time.sleep(0.05)
        w.writerow([f"{ch}/{name}", ch, m["ts"][:10], m["author"], m["author_id"], m["bot"],
                    sum(x["count"] for x in m["reactions"]), m["id"], m["content"][:300]])
        if n % 100 == 0:
            print(f"  {n}/{len(rows)}", flush=True)
print(f"Done: {ok} downloaded, {fail} failed -> {OUT}")
