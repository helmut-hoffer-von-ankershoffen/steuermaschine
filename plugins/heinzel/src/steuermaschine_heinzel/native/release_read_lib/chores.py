import argparse, json, os, re, subprocess
from . import wire  # moved: records, processes and what used to be separate scripts
from ..release_lib import stage
from ..tasks_lib import schema
CORE = "helmut-hoffer-von-ankershoffen/heinzel"
CORE_DIR = wire.core_checkout()  # moved: the read-only core checkout, from the plugin's settings
PR_RE = re.compile(r"(?:#|PR\s*|pull/)(\d{3,4})\b")


def pr_refs(text):
    return sorted({int(m) for m in PR_RE.findall(text or "")})


def triage(beads, shows, merged):
    """beads: overdue list; shows: id -> text; merged: set of merged PR numbers -> [(id, title, [prs])] closable."""
    out = []
    for b in (b for b in beads if not schema.from_hz(b)):  # what the owner sent from hz is never closed by a sweep
        hit = [n for n in pr_refs(shows.get(b["id"], "")) if n in merged]
        if hit:
            out.append((b["id"], b["title"][:70], hit))
    return out


def sh(*a):
    return wire.run(a, capture_output=True, text=True).stdout


def cmd_triage(a):
    beads = json.loads(sh("bd", "list", "--overdue", "--json"))
    shows = {b["id"]: sh("bd", "show", b["id"]) for b in beads}
    nums = sorted({n for t in shows.values() for n in pr_refs(t)})
    merged = {n for n in nums if sh("gh", "pr", "view", str(n), "-R", CORE, "--json", "state", "-q", ".state").strip() == "MERGED"}
    rows = triage(beads, shows, merged)
    print(f"{len(beads)} overdue, {len(rows)} reference a merged PR (verify before closing):")
    for i, t, prs in rows:
        print(f"  {i}  {t}  merged: {','.join('#%d' % n for n in prs)}  -> bd close {i} --reason 'merged #{prs[-1]}'")


# [0-9], not \d: \d matches any Unicode digit; ASCII-only like Core scripts/release_candidate.py
RC = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+rc[1-9][0-9]*")  # NOSONAR


def read(path):
    """One REST path of Core for `stage`; None for what is not there. Raises stage.Unread for what cannot be read."""
    done = wire.run(("gh", "api", f"repos/{CORE}/{path}"), capture_output=True, text=True)
    if done.returncode and ("404" in done.stderr or "Not Found" in done.stderr):
        return None
    try:
        if not done.returncode:  # gh prints the body of an error too
            return json.loads(done.stdout)
    except ValueError:
        pass
    raise stage.Unread(f"{path} cannot be read ({' '.join(done.stderr.split())[:120] or 'no answer'})")


def cmd_post(a):
    v = a.version
    about = stage.About(version=v, stage=stage.CANDIDATE) if RC.fullmatch(v) else stage.about(read, v)
    if about.stage not in (stage.CANDIDATE, stage.RELEASE):  # never the steps of a release on a guess: they close beads and tell the owner it is live
        print(f"No checklist for v{v}: {about.line(0.0).partition(': ')[2] or 'nothing is tagged or published under this number'}")
        return 75 if about.stage else 1
    if about.stage == stage.CANDIDATE:  # a release candidate is a pre-release: never Latest, never stable, never live on the Mini
        print(f"Post-publish checklist for release candidate v{v} (a pre-release: not Latest, not stable; run in order):\n"
              f"  1. sm release train resume-ci --dry-run ; then without --dry-run\n  2. when main CI runs: sm ci rerun\n"
              f"  3. sm why {v}   (the pre-release, PyPI and iOS state of the candidate)\n"
              f"  4. beads stay open: a candidate releases nothing (no stamp-released); the Mini's stable hz does not take it\n"
              f"  5. sm note 'v{v} release candidate published (pre-release, for Beta and Dev only)'")
        return 0
    print(f"Post-publish checklist for v{v} (run in order):\n  1. sm release train resume-ci --dry-run ; then without --dry-run\n"
          f"  2. when main CI runs: sm ci rerun\n  3. sm release verify --mini   (expect latest={v} cli=daemon=web={v})\n"
          f"  4. close beads: sm work stamp-released --version {v} ; then the evidence table: sm work sweep\n"
          f"  5. PushNotification: 'Heinzelmaennchen {v} is live on the Mini (cli/web/daemon {v})' after step 3 shows mismatch=false")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="sm release after", description=__doc__)
    s = p.add_subparsers(dest="c", required=True)
    s.add_parser("overdue-triage", help="list overdue beads whose referenced PRs are merged").set_defaults(f=cmd_triage)
    r = s.add_parser("post-publish", help="print the release-post-publish checklist"); r.add_argument("version"); r.set_defaults(f=cmd_post)
    a = p.parse_args(argv); return a.f(a) or 0

