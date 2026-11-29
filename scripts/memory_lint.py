#!/usr/bin/env python3
"""memory_lint.py — SessionStart guard against accrued memory drift.

WHY THIS EXISTS (2026-09-09). A full hand review of the memory repo found nine
stale facts. Five of them had a single machine-checkable ground truth and would
have been caught in seconds: a deploy pointer three commits behind, a rollback
file named nowhere, four device IPs two migrations out of date, and an alert
slot recorded as occupied after it was cleared. This checks exactly that class —
facts with one ground truth — and deliberately nothing else. The prose in memory
is hand-curated judgement and is none of this script's business.

CONTRACT: read-only, silent when clean, bounded by an 8 s alarm, and it must
never print a credential (it reads core.config_entries, which holds device
passwords — only title / device_name / host are ever touched).
"""

import glob
import hashlib
import json
import os
import re
import signal
import subprocess
import sys

MEM = "/home/em/.claude/projects/-home-em-development/memory"
REPO = "/home/em/development/HomeAssistant"
APPS = "/mnt/ha_addons/a0d7b954_appdaemon/apps"
STORAGE = "/mnt/ha/.storage"
CTRL = "appdaemon/apps/energy_controller.py"
IP_RE = re.compile(r"192\.168\.1\.\d{1,3}")
# Lines that are deliberately recording an OLD fact are not drift. Keeping this
# list short on purpose: a lint that cries wolf gets ignored, and a lint that
# suppresses too much stops being worth running.
HISTORICAL = ("was ", "were ", "history", "historical", "dead", "removed",
              "cleared", "superseded", "moved", "retired", "old ", "no longer",
              # added 2026-10-01: a sentence that states its own correction is the
              # STRONGEST evidence the quoted value is history, and these were the
              # words the live false positive actually used.
              "corrected", "stale", "had fixed", "reintroduce")


def is_historical(line, neighbours=()):
    """True when this IP is being DISCUSSED, not asserted.

    ⚠⚠ THE WINDOW MATTERS, NOT JUST THE LINE (widened 2026-10-01). Memory wraps at ~100
    cols, so a correction routinely lands on the NEXT line. The live false positive:
    `project_energy_controller.md:196` quotes a stale `192.168.1.253` that a doc audit had
    FIXED, and the sentence continues on line 197 with "Both corrected to `.6`/`.7`
    against two agreeing sources". Judging line 196 alone, the lint called correct memory
    stale at every session start — and a permanent false warning teaches the reader to
    skip the lint, including a real hit. `neighbours` = the adjacent lines of the same
    paragraph; any historical marker in the window exempts the hit.
    """
    for l in (line,) + tuple(neighbours):
        low = l.lower()
        if any(k in low for k in HISTORICAL):
            return True
    return False

warn = []


def bail(*_a):
    # A hung Samba read must not eat the SessionStart budget. Say so and stop.
    print("⚑ memory lint: timed out (Samba or HA slow) — skipped")
    sys.stdout.flush()
    os._exit(0)


def sh(cmd, cwd=None, timeout=5):
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip()
    except Exception:
        return ""


def md5(path):
    try:
        with open(path, "rb") as fh:
            return hashlib.md5(fh.read()).hexdigest()
    except Exception:
        return None


def load_memory():
    out = {}
    for p in sorted(glob.glob(MEM + "/*.md")):
        try:
            out[os.path.basename(p)] = open(p, encoding="utf-8").read()
        except Exception:
            pass
    return out


def check_deploy_pointer(alltext):
    """The newest commits touching the controller must be named somewhere in memory,
    and what is RUNNING must match what is committed. Five, not one: a quick
    follow-up commit used to hide the unrecorded one before it (5066b99, 2026-10)."""
    recent = sh(["git", "log", "-5", "--format=%h %s", "--", CTRL], cwd=REPO) or ""
    for row in recent.splitlines():
        head, _, subject = row.partition(" ")
        if head and head not in alltext:
            warn.append("energy_controller %s not named in memory (%s)" % (head, subject[:60]))
    live, repo = md5(APPS + "/energy_controller.py"), md5(REPO + "/" + CTRL)
    if live and repo and live != repo:
        warn.append("live energy_controller.py differs from the repo copy — undeployed or hand-edited")


def check_rollback_files(alltext):
    """Every rollback file on the addon share should be findable in memory —
    an unnamed one is a deploy nobody wrote down."""
    orphans = []
    for p in sorted(glob.glob(APPS + "/energy_controller.py.*")):
        suffix = os.path.basename(p).split("energy_controller.py.", 1)[-1]
        if suffix and suffix not in alltext:
            orphans.append(suffix)
    if orphans:
        warn.append("rollback file(s) on the server named nowhere in memory: " + ", ".join(orphans))


def check_device_ips(mem):
    """A memory line that pairs a device's own name with an IP that is not the
    device's live IP. Catches the class where an address moves in one session and
    the device's own project file never hears about it."""
    try:
        entries = json.load(open(STORAGE + "/core.config_entries"))["data"]["entries"]
    except Exception:
        return
    live = {}
    for e in entries:
        data = e.get("data") or {}
        host = data.get("host")
        if not isinstance(host, str) or not IP_RE.fullmatch(host):
            continue
        for token in (e.get("title"), data.get("device_name")):
            if isinstance(token, str) and len(token) >= 8:
                live[token.lower()] = host
    hits = []
    for name, text in mem.items():
        for n, line in enumerate(text.splitlines(), 1):
            ips = set(IP_RE.findall(line))
            if not ips:
                continue
            # same-paragraph window: a wrapped sentence states its correction next door
            lines_all = text.splitlines()
            window = lines_all[max(0, n - 3):n + 2]
            if is_historical(line, tuple(window)):
                continue
            low = line.lower()
            for token, ip in live.items():
                # Word-boundary match: bare "bt-proxy" must not match
                # "bt-proxy-dining", which is a different device.
                if not re.search(r"(?<![a-z0-9-])%s(?![a-z0-9-])" % re.escape(token), low):
                    continue
                if ip not in ips:
                    hits.append("%s:%d %s -> live %s, memory says %s"
                                % (name, n, token, ip, "/".join(sorted(ips))))
    for h in hits[:4]:
        warn.append("stale IP? " + h)
    if len(hits) > 4:
        warn.append("stale IP? ...and %d more" % (len(hits) - 4))


def check_alert_slots(mem):
    """Memory naming an entity for an alert slot the live helper no longer holds.
    Slot numbers repeat across families (reachability 2 and stall 2 are different
    helpers), so the line's family word picks which helper to compare against."""
    try:
        cfg = json.load(open("/home/em/.claude.json"))
        auth = cfg["projects"]["/home/em/development"]["mcpServers"]["home-assistant"]["headers"]["Authorization"]
        token = auth.replace("Bearer ", "")
    except Exception:
        return
    out = sh(["curl", "-s", "-m", "3", "-H", "Authorization: Bearer " + token,
              "http://homeassistant.local:8123/api/states"], timeout=5)
    if not out:
        return
    try:
        states = json.loads(out)
    except Exception:
        return
    families = "reachability|stall|battery|flood|airtag|detection"
    slots = {}
    for s in states:
        m = re.fullmatch(r"input_text\.ha_alert_manager_(%s)_(\d+)" % families, s.get("entity_id", ""))
        if m:
            slots[(m.group(1), m.group(2))] = (s.get("state") or "").strip()
    ent_re = re.compile(r"\b((?:binary_)?sensor\.[a-z0-9_]+)")
    slot_re = re.compile(r"(?:\b(%s)\s+)?slot (\d{1,2})\b" % families, re.I)
    fam_re = re.compile(r"\b(%s)\b" % families, re.I)
    for name, text in mem.items():
        for n, line in enumerate(text.splitlines(), 1):
            m = slot_re.search(line)
            if not m or is_historical(line):
                continue
            # family: the word right before "slot", else any family word on the
            # line, else reachability (the original, unqualified meaning)
            fam = m.group(1) or (fam_re.search(line) or [None, "reachability"])[1]
            key = (fam.lower(), m.group(2))
            if key not in slots:
                continue
            for ent in ent_re.findall(line):
                if ent not in slots[key]:
                    warn.append("%s slot %s: memory names %s, live slot = %s (%s:%d)"
                                % (key[0], key[1], ent, slots[key] or "EMPTY", name, n))
                    break


def check_committed_secrets():
    """A credential literal in a file git tracks. All three repos are pushed to
    GitHub and claude-config is PUBLIC, so this is the one lint finding that is
    urgent rather than tidy.

    WHY IT EXISTS (2026-09-09): the Frigate config carried a real MQTT password
    in 5 commits (2026-03-18 to 05-26) because sanitising it to
    {FRIGATE_*_PASSWORD} placeholders is a MANUAL step in the deploy workflow.
    That password has since been rotated and HEAD is clean, but nothing stops the
    next forgotten substitution. Entropy + a placeholder/expression filter is
    enough: real secrets are high-entropy literals, while the things that look
    like them here are variable reads (process.env.HA_TOKEN), paths
    (credentials=/etc/cifs.creds) and templates ({FOO}, !secret).

    ⚠ NEVER prints the value — file, line, key and shape only.
    """
    import math
    KEY = re.compile(r"""(?i)\b([a-z_]*(?:password|passwd|token|api[_-]?key|psk)[a-z_]*)"""
                     r"""["']?\s*[:=]\s*["']?([^\s"',&#]+)""")
    JWT = re.compile(r"eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}")
    SKIP = (".pdf", ".png", ".jpg", ".jpeg", ".gif", ".zip", ".gz", ".ico", ".woff", ".woff2")
    BENIGN = re.compile(r"""(?i)^(\{|<|!secret|your|xxx+|changeme|redacted|example|placeholder"""
                        r"""|none|null|true|false|/|\$)""")
    EXPR = re.compile(r"""[()\[\]$]|\.env|self\.|os\.|process\.|args|\.get|getenv|hass\.""")
    # A bare identifier, or a dotted chain like tokenInput.value / this._token —
    # code READING a credential, never the credential itself.
    IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
    # A PLAIN http(s) ENDPOINT IS NOT A CREDENTIAL (added 2026-10-01). This guard cried
    # wolf at every session start on
    #   HomeAssistant/envoy_token_lifetime_probe.py:36  TOKENS = "https://entrez.enphaseenergy.com/tokens"
    # — Enphase's PUBLIC token-issuing endpoint, flagged only because the key is named
    # TOKENS and the URL is 39 chars at entropy 3.9. A permanent false positive is not
    # harmless: it trains the reader to skip the whole lint, including a real hit.
    # ⚠ DELIBERATELY NARROW — no userinfo (`@`) and no query (`?`), so a URL that really
    # does carry a credential (https://u:p@host, …?api_key=…) is STILL flagged. Applies
    # in every file type, since a bare endpoint in YAML is no more secret than in code.
    URL_SAFE = re.compile(r"(?i)^https?://[^\s@?]+$")
    # A FILENAME IS NOT A SECRET (2026-10-01): `TOKEN_FILE = "spotifyplus_tokens.json"`
    # is 23 chars at entropy 3.7 and flagged purely for the key name.
    FILENAME = re.compile(r"""(?i)^[\w.\-]+\.(json|ya?ml|txt|log|db|sqlite3?|csv|ini|conf"""
                          r"""|cfg|pem|crt|key|png|jpe?g|py|js|sh|md|html?|pdf)$""")
    # ☢ AND THE DISCRIMINATOR THAT KEEPS THE QUOTED-LITERAL FIX FROM CRYING WOLF:
    # a REAL token is random, so it carries DIGITS. A quoted, identifier-shaped,
    # DIGIT-FREE value is a NAMED CONSTANT — e.g. `refresh_token: 'longLivedAccessToken'`,
    # which is HA's own internal magic string (see .claude/skills/verifier-ha-panel/
    # drive.js:10), not a credential. `token = "aB3kR9zQ7mN2xV5pL8wT1cY4"` has digits and
    # is still caught. ⚠ The one real password ever committed (12 lowercase letters, no
    # digits) was in YAML, where IDENT never applied — so this costs nothing there.
    HAS_DIGIT = re.compile(r"\d")

    def entropy(s):
        return -sum((s.count(c) / len(s)) * math.log2(s.count(c) / len(s))
                    for c in set(s)) if s else 0.0

    seen = set()
    for repo in (REPO, MEM, "/home/em/.claude-config"):
        listing = sh(["git", "ls-files"], cwd=repo, timeout=8)
        if not listing or repo in seen:
            continue
        seen.add(repo)
        for rel in listing.split("\n"):
            if not rel or rel.lower().endswith(SKIP):
                continue
            try:
                text = open(os.path.join(repo, rel), encoding="utf-8").read()
            except Exception:
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if len(line) > 400:
                    continue
                if JWT.search(line):
                    warn.append("⚠ SECRET in a TRACKED file — %s:%d carries a JWT-shaped "
                                "token. Sanitize before it is pushed." % (rel, n))
                    continue
                m = KEY.search(line)
                if not m:
                    continue
                # `password:` inside backticks is PROSE about credentials — the
                # security-hardening notes discuss the very keys we scan for.
                if m.start() > 0 and line[m.start() - 1] == "`":
                    continue
                # Strip wrapping punctuation BOTH ends: a value written as
                # `<REDACTED>` in prose starts with a backtick, which hid it from
                # the placeholder test (caught 2026-09-09 on frigate_cameras.md).
                val = m.group(2).strip("`\"'").rstrip("}\"';,)`")
                # ☢ A QUOTED VALUE IS A LITERAL, AND A LITERAL IS NEVER A VARIABLE READ
                # (blind spot found 2026-10-01 by a differential case the guard failed).
                # The IDENT filter exists for `this._token = tokenInput.value`, but the
                # quote-stripping above destroys the only signal separating that from
                # `token = "aB3kR9zQ7mN2xV5pL8wT1cY4"` — an alphanumeric token literal is
                # SHAPE-IDENTICAL to an identifier, so in code files the guard silently
                # skipped exactly the leak it exists to catch. Record the quoting BEFORE
                # the strip and let only UNQUOTED values reach IDENT/EXPR.
                quoted = m.start(2) > 0 and line[m.start(2) - 1] in "\"'"
                # ⚠⚠ THE CODE-SHAPE FILTERS APPLY TO CODE ONLY. In a .js file
                # `this._token = tokenInput.value` is a variable read; in a YAML
                # config `password: someplaintext` IS the credential — and the one
                # real password ever committed here was 12 lowercase letters, i.e.
                # SHAPE-IDENTICAL to an identifier. Applying IDENT everywhere made
                # this guard blind to the exact thing it exists to catch (caught by
                # the differential test against the 2026-05-26 blob, 2026-09-09).
                is_code = rel.lower().endswith((".js", ".cjs", ".mjs", ".py", ".ts", ".sh"))
                if (BENIGN.match(val) or URL_SAFE.match(val) or FILENAME.match(val)
                        or len(val) < 8 or entropy(val) < 3.0
                        or (is_code and not quoted
                            and (EXPR.search(val) or IDENT.match(val)))
                        or (is_code and quoted and IDENT.match(val)
                            and not HAS_DIGIT.search(val))):
                    # ⚠ THRESHOLDS ARE EVIDENCE-BASED, DO NOT RAISE THEM CASUALLY.
                    # The one real password ever committed here (frigate MQTT,
                    # 2026-03/05) is 12 chars at entropy 3.08 — an earlier 3.4 cut
                    # was blind to it. 8/3.0 found exactly one true positive across
                    # 1074 commits and three repos, with zero false positives.
                    continue
                warn.append("⚠ SECRET in a TRACKED file — %s/%s:%d key=%s "
                            "(len %d, entropy %.1f). Sanitize before it is pushed."
                            % (os.path.basename(repo), rel, n, m.group(1), len(val), entropy(val)))


def check_repo_state():
    """The two sync'd repos are covered by session_start.sh; this is the third one."""
    if not os.path.isdir(REPO + "/.git"):
        return
    dirty = sh(["git", "status", "--porcelain"], cwd=REPO)
    if dirty:
        warn.append("HomeAssistant repo has %d uncommitted file(s)" % len(dirty.splitlines()))
    ahead = sh(["git", "rev-list", "--count", "@{u}..HEAD"], cwd=REPO)
    if ahead.isdigit() and int(ahead) > 0:
        warn.append("HomeAssistant repo: %s unpushed commit(s)" % ahead)


def check_docs_drift():
    """Documentation drift (owner's upkeep plan, 2026-11-05): repo vs live, Assist prompt, generated
    manual facts, PDF rebuilt, delta-audit due. The checker prints its own '⚑ docs:' lines."""
    tool = os.path.join(REPO, "tools", "doc_drift_check.py")
    if not os.path.exists(tool):
        return
    try:
        r = subprocess.run([sys.executable, tool], capture_output=True, text=True, timeout=5)
    except subprocess.TimeoutExpired:
        warn.append("docs: drift check timed out")
        return
    for line in r.stdout.splitlines():
        if line.startswith("⚑ "):
            warn.append(line[2:])


def check_broken_refs():
    """Broken references Watchman cannot see (owner, 2026-11-16): AppDaemon apps, JS panels, helper values
    that name an entity, and references unavailable for a week. The checker prints its own '⚑ refs:' lines."""
    tool = os.path.join(REPO, "tools", "ref_check.py")
    if not os.path.exists(tool):
        return
    try:
        r = subprocess.run([sys.executable, tool], capture_output=True, text=True, timeout=4)
    except subprocess.TimeoutExpired:
        return
    for line in r.stdout.splitlines():
        if line.startswith("⚑ "):
            warn.append(line[2:])


def check_spotifyplus_patch():
    """Local spotifyplus-card patch (owner 2026-11-15, Search opens empty). A HACS card update silently
    overwrites it; warn so it gets re-applied with HomeAssistant/tools/patch_spotifyplus_card.py."""
    js = "/mnt/ha/www/community/spotifyplus_card/spotifyplus_card.js"
    try:
        with open(js, encoding="utf-8", errors="replace") as f:
            if "LOCAL PATCH" not in f.read():
                warn.append("spotifyplus-card patch MISSING (card updated?) - run HomeAssistant/tools/patch_spotifyplus_card.py")
    except OSError:
        pass


def check_projects_board():
    """HA Projects board generated from memory (owner 2026-11-28, reference_projects_board.md): every project
    file carries a `<!-- board` block or a `<!-- no-board: reason -->` line, and the blocks must validate."""
    missing = [os.path.basename(f) for f in sorted(glob.glob(os.path.join(MEM, "project_*.md"))
                                                    + glob.glob(os.path.join(MEM, "*_project.md")))
               if not re.search(r"^<!-- (board|no-board:)", open(f, encoding="utf-8").read(), re.M)]
    if missing:
        warn.append("board: project file(s) with no board block or no-board line: " + ", ".join(missing[:6]))
    tool = os.path.expanduser("~/.claude-config/scripts/sync_projects_board.py")
    try:
        r = subprocess.run([sys.executable, tool, "--check"], capture_output=True, text=True, timeout=3)
    except subprocess.TimeoutExpired:
        return
    for line in r.stderr.splitlines():
        if line.startswith("⚑ "):
            warn.append(line[2:])


def main():
    signal.signal(signal.SIGALRM, bail)
    signal.alarm(8)
    mem = load_memory()
    if not mem:
        return
    alltext = "\n".join(mem.values())
    check_deploy_pointer(alltext)
    check_rollback_files(alltext)
    check_device_ips(mem)
    check_alert_slots(mem)
    check_projects_board()
    check_committed_secrets()
    check_repo_state()
    check_docs_drift()
    check_broken_refs()
    check_spotifyplus_patch()
    signal.alarm(0)
    for w in warn[:12]:
        print("⚑ " + w)


if __name__ == "__main__":
    main()
