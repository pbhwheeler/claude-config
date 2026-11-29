#!/usr/bin/env python3
"""sync_projects_board.py — build the HA Projects dashboard (/ha-projects) from MEMORY.

WHY (owner 2026-11-28): the board was a hand-kept second copy (HomeAssistant/projects.yaml) and fell three
weeks behind while memory stayed current. Now memory is the ONE record and the board is generated, like the
"Waiting on you" list (sync_ha_todo.py).

SOURCE: every memory file may end with a board block, an HTML comment holding a YAML list:

    <!-- board — ...free text...
    - section: Energy          # must be a section named in the layout block
      order: 10                # sort key inside the section (gaps of 10; sub-items follow their parent)
      status: live             # live | decide | watching | planning | parked | retired
      name: Energy Controller — "The Ladder"
      note: One or two sentences, plain text.
    -->

reference_projects_board.md also holds the ONE layout block (`<!-- board-layout`: section order + icons,
standing risks) and the items that have no project file of their own.

USAGE:  sync_projects_board.py          rebuild; deploy only if the content changed (hook use)
        sync_projects_board.py --force  deploy even if unchanged
        sync_projects_board.py --check  validate and print a summary, deploy nothing
OUTPUT: ~/.cache/ha_projects_board.yaml (the rendered doc) → HomeAssistant/deploy_projects_lovelace.py
        (PROJECTS_SRC). `updated` on the board = the date the CONTENT last changed (America/Los_Angeles).
Silent and exit 0 when HA is unreachable — this runs from hooks; the next memory edit retries.
"""
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import yaml

MEM = "/home/em/.claude/projects/-home-em-development/memory"
DEPLOY = "/home/em/development/HomeAssistant/deploy_projects_lovelace.py"
CACHE = os.path.expanduser("~/.cache/ha_projects_board.json")
OUT = os.path.expanduser("~/.cache/ha_projects_board.yaml")
STATUSES = {"live", "decide", "watching", "planning", "parked", "retired"}
BLOCK = re.compile(r"^<!-- board(-layout)?\b[^\n]*\n(.*?)\n-->", re.S | re.M)   # at a line start: prose may quote "<!-- board"


def collect():
    layout, items, problems = None, [], []
    for path in sorted(glob.glob(f"{MEM}/*.md")):
        text = open(path, encoding="utf-8").read()
        for m in BLOCK.finditer(text):
            fname = os.path.basename(path)
            try:
                body = yaml.safe_load(m.group(2))
            except yaml.YAMLError as e:
                problems.append(f"{fname}: board block is not valid YAML ({e.__class__.__name__})")
                continue
            if m.group(1):
                layout = body
                continue
            for it in body or []:
                if not isinstance(it, dict) or not it.get("name"):
                    problems.append(f"{fname}: board item without a name")
                    continue
                it["_file"] = fname
                items.append(it)
    return layout, items, problems


def build(layout, items, problems):
    names = [s["name"] for s in layout["sections"]]
    secs = {n: [] for n in names}
    for it in items:
        if it.get("status") not in STATUSES:
            problems.append(f"{it['_file']}: '{it['name']}' has status {it.get('status')!r}")
        sec = it.get("section")
        if sec not in secs:
            problems.append(f"{it['_file']}: '{it['name']}' names unknown section {sec!r}")
            secs.setdefault("⚠ Unsorted", []).append(it)
        else:
            secs[sec].append(it)
    icons = {s["name"]: s.get("icon", "") for s in layout["sections"]}
    out = []
    for n, its in secs.items():
        its.sort(key=lambda i: (i.get("order", 9999), i["_file"]))
        out.append({"name": n, "icon": icons.get(n, "⚠️"),
                    "items": [{k: i[k] for k in ("name", "status", "note") if i.get(k)} for i in its]})
    return {"sections": out, "risks": layout.get("risks") or []}


def main():
    args = sys.argv[1:]
    layout, items, problems = collect()
    if not layout:
        print("sync_projects_board: no board-layout block in memory — nothing built", file=sys.stderr)
        return 1 if "--check" in args else 0
    doc = build(layout, items, problems)
    for p in problems:
        print(f"⚑ board: {p}", file=sys.stderr)
    if "--check" in args:
        n = sum(len(s["items"]) for s in doc["sections"])
        print(f"board: {n} items in {len(doc['sections'])} sections, {len(doc['risks'])} risks, "
              f"{len(problems)} problem(s)")
        return 1 if problems else 0
    digest = hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    try:
        cache = json.load(open(CACHE))
    except (OSError, ValueError):
        cache = {}
    if cache.get("hash") == digest and "--force" not in args:
        return 0
    updated = (cache.get("updated") if cache.get("hash") == digest
               else datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d"))
    doc = {"updated": updated, **doc}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        yaml.safe_dump(doc, f, allow_unicode=True, sort_keys=False, width=1000)
    r = subprocess.run([sys.executable, DEPLOY], env={**os.environ, "PROJECTS_SRC": OUT},
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        print("sync_projects_board: deploy failed (HA unreachable?) — will retry on the next edit",
              file=sys.stderr)
        return 0
    with open(CACHE, "w") as f:
        json.dump({"hash": digest, "updated": updated}, f)
    if "-v" in args:
        print(r.stdout.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
