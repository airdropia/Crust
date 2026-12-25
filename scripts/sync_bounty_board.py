#!/usr/bin/env python3
"""Sync the Crust living bounty board.

Reads the canonical ledger `bounties/ledger.json`, refreshes live GitHub
metadata (issue state, labels, comment counts, latest activity, linked PRs) for
every bounty issue, and regenerates `BOUNTIES.md` at the repository root, the
fallback ledger copy used by the `bounty.crust.trade` image, and the public
pages that show ledger data (`site/contributors.html` and `.json`, `site/research.html`).

Manual fields are never changed here: slot `status`, `stage`, `contributor`,
rewards, notes and every payout field (`tx_signature`, `paid_*`) are owned by
the maintainer and by `scripts/bounty_payout.mjs`.

Usage:
  python3 scripts/sync_bounty_board.py              # live GitHub sync
  python3 scripts/sync_bounty_board.py --offline    # regenerate from the ledger only
  python3 scripts/sync_bounty_board.py --check      # exit 1 if BOUNTIES.md is stale
  python3 scripts/sync_bounty_board.py --check --base-ref origin/main
      # also refuse a duplicate acceptance: a slot already accepted at the
      # base ref whose contributor or accepted_at is rewritten (default
      # base in --check mode: HEAD)

Auth: `GITHUB_TOKEN` env var, otherwise the `gh` CLI token if available,
otherwise unauthenticated public API requests.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import build_contributors

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT / "svm-notes" / "scripts"))
import build_portal  # noqa: E402
import build_catalog  # noqa: E402

LEDGER = ROOT / "bounties" / "ledger.json"
BOARD = ROOT / "BOUNTIES.md"
SITE_COPY = ROOT / "bounty-site" / "data" / "ledger.json"

STATUSES = ("open", "active", "accepted", "paid")
STATUS_LABEL = {
    "open": "🟢 Open",
    "active": "🟡 Active",
    "accepted": "🔵 Accepted · payout pending",
    "paid": "✅ Paid",
}
STAGE_LABEL = {
    "open_for_activation": "open for activation",
    "activation_requested": "activation requested",
    "activated_report_pending": "activated · report pending",
    "activated_pr_pending": "activated · PR pending",
    "report_submitted": "report posted · awaiting review",
    "accepted_awaiting_address": "accepted · awaiting payout address",
    "paid": "paid",
}
API = "https://api.github.com"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_ledger(path: Path = LEDGER) -> dict:
    with open(path, encoding="utf-8") as fh:
        ledger = json.load(fh)
    validate_ledger(ledger)
    return ledger


def validate_ledger(ledger: dict) -> None:
    ids = set()
    for slot in ledger["slots"]:
        sid = slot["slot_id"]
        if sid in ids:
            raise SystemExit(f"duplicate slot_id {sid}")
        ids.add(sid)
        if "claim_require_star_and_fork" in slot and type(slot["claim_require_star_and_fork"]) is not bool:
            raise SystemExit(f"{sid}: claim_require_star_and_fork must be a boolean")
        if slot["status"] not in STATUSES:
            raise SystemExit(f"{sid}: invalid status {slot['status']!r}")
        if slot["status"] == "paid" and not slot.get("tx_signature"):
            raise SystemExit(f"{sid}: status paid without tx_signature")
        if slot["status"] != "paid" and slot.get("tx_signature"):
            raise SystemExit(f"{sid}: tx_signature set but status is {slot['status']}")


# Fields that identify an acceptance itself: who was accepted, and when.
# Rewriting either on a slot that is already accepted means a second,
# competing acceptance record — the PR #423 / PR #424 collision, where two
# sessions recorded CC-03's acceptance in the same hour and one PR had to
# be closed as a duplicate. Credit refinements stay allowed: PR #423
# legitimately re-pointed PQ-01's pr_url (#376 -> #399) and rewrote its
# note after PR #400 accepted it, without touching contributor or
# accepted_at. Payouts (accepted -> paid) never touch these fields either.
ACCEPTANCE_IDENTITY_FIELDS = ("contributor", "contributor_id", "accepted_at")
ALREADY_ACCEPTED_STATUSES = ("accepted", "paid")


def duplicate_acceptance_errors(base: dict, new: dict) -> list[str]:
    """Errors for slots already accepted in `base` whose acceptance identity
    is rewritten by `new`. An empty list means no duplicate acceptance."""
    base_slots = {s["slot_id"]: s for s in base.get("slots", [])}
    errors = []
    for slot in new.get("slots", []):
        old = base_slots.get(slot["slot_id"])
        if old is None or old.get("status") not in ALREADY_ACCEPTED_STATUSES:
            continue
        changed = [f for f in ACCEPTANCE_IDENTITY_FIELDS if old.get(f) != slot.get(f)]
        if changed:
            errors.append(
                f"{slot['slot_id']}: already accepted "
                f"(contributor={old.get('contributor')!r}, accepted_at={old.get('accepted_at')!r}); "
                f"this change rewrites {', '.join(changed)} — duplicate acceptance refused. "
                "Refine note/pr_url/acceptance_comment_url instead, or revert the "
                "earlier acceptance in its own change first."
            )
    return errors


def load_ledger_at_ref(ref: str) -> dict | None:
    """The ledger as committed at a git ref, or None if it cannot be read."""
    rel = LEDGER.relative_to(ROOT).as_posix()
    try:
        out = subprocess.run(["git", "show", f"{ref}:{rel}"], cwd=ROOT,
                             capture_output=True, text=True, timeout=30)
    except Exception:  # noqa: BLE001
        return None
    if out.returncode != 0:
        return None
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError:
        return None


def github_token() -> str | None:
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        return tok
    if shutil.which("gh"):
        try:
            out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except Exception:  # noqa: BLE001
            pass
    return None


def gh_get(path: str, token: str | None):
    req = urllib.request.Request(API + path, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "crust-bounty-board-sync",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)


def fetch_issue_meta(repo: str, number: int, token: str | None) -> dict:
    issue = gh_get(f"/repos/{repo}/issues/{number}", token)
    meta = {
        "title": issue.get("title"),
        "url": issue.get("html_url"),
        "state": issue.get("state"),
        "labels": sorted(l["name"] for l in issue.get("labels", []) if isinstance(l, dict)),
        "comments": issue.get("comments", 0),
        "updated_at": issue.get("updated_at"),
        "last_comment": None,
        "linked_prs": [],
    }
    if meta["comments"]:
        page = (meta["comments"] - 1) // 100 + 1
        comments = gh_get(f"/repos/{repo}/issues/{number}/comments?per_page=100&page={page}", token)
        if comments:
            last = comments[-1]
            meta["last_comment"] = {
                "author": (last.get("user") or {}).get("login"),
                "created_at": last.get("created_at"),
                "url": last.get("html_url"),
            }
    prs: dict[int, dict] = {}
    try:
        page = 1
        while True:
            events = gh_get(f"/repos/{repo}/issues/{number}/timeline?per_page=100&page={page}", token)
            for ev in events:
                if ev.get("event") != "cross-referenced":
                    continue
                src = (ev.get("source") or {}).get("issue") or {}
                same_repo = ((src.get("repository") or {}).get("full_name") or repo).lower() == repo.lower()
                if "pull_request" in src and src.get("number") and same_repo:
                    pr = src["pull_request"]
                    state = "merged" if pr.get("merged_at") else src.get("state")
                    prs[src["number"]] = {
                        "number": src["number"],
                        "title": src.get("title"),
                        "state": state,
                        "url": src.get("html_url"),
                        "author": (src.get("user") or {}).get("login"),
                    }
            if len(events) < 100:
                break
            page += 1
    except urllib.error.HTTPError as err:
        print(f"warning: timeline for #{number} unavailable ({err.code})", file=sys.stderr)
    meta["linked_prs"] = [prs[k] for k in sorted(prs)]
    return meta


def sync_github(ledger: dict, repo: str) -> bool:
    token = github_token()
    ok = True
    # Slots on another repository carry "issue_repo"; their metadata is stored under
    # "<issue_repo>#<number>" so it never collides with a Crust issue of the same number.
    targets: dict[str, tuple[str, int]] = {}
    for s in ledger["slots"]:
        srepo = s.get("issue_repo") or repo
        key = str(int(s["issue"])) if srepo.lower() == repo.lower() else f"{srepo}#{int(s['issue'])}"
        targets[key] = (srepo, int(s["issue"]))
    for k in ledger.get("issues", {}):
        if "#" in k:
            krepo, knum = k.rsplit("#", 1)
            targets.setdefault(k, (krepo, int(knum)))
        else:
            targets.setdefault(k, (repo, int(k)))
    issues = ledger.setdefault("issues", {})
    for key in sorted(targets):
        trepo, n = targets[key]
        try:
            meta = fetch_issue_meta(trepo, n, token)
        except Exception as err:  # noqa: BLE001
            print(f"warning: could not fetch #{n}: {err}", file=sys.stderr)
            ok = False
            continue
        prev = issues.get(key, {})
        prev.update(meta)
        issues[key] = prev
    if ok:
        ledger["synced_at"] = now_iso()
        ledger["sync_source"] = f"github:{repo}"
    return ok


def fmt_sol(x: float) -> str:
    return f"{x:.2f} SOL"


def totals(ledger: dict) -> dict:
    slots = ledger["slots"]
    t = {"slots": len(slots)}
    t["total_sol"] = round(sum(float(s["reward_sol"]) for s in slots), 9)
    for st in STATUSES:
        group = [s for s in slots if s["status"] == st]
        t[f"{st}_slots"] = len(group)
        t[f"{st}_sol"] = round(sum(float(s["reward_sol"]) for s in group), 9)
    t["committed_unpaid_sol"] = round(t["total_sol"] - t["paid_sol"], 9)
    return t


def md_escape(text) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def contributor_cell(slot: dict) -> str:
    c = slot.get("contributor")
    if not c:
        return "— (unclaimed)"
    cell = f"[@{c}](https://github.com/{c})"
    if slot.get("contributor_x"):
        cell += f" ({slot['contributor_x']})"
    return cell


def receipt_cell(slot: dict) -> str:
    sig = slot.get("tx_signature")
    if slot.get("status") == "paid" and sig:
        asset = slot.get("paid_asset") or "SOL"
        amount = slot.get("paid_amount")
        label = f"{amount} {asset}" if amount is not None else "receipt"
        return f"[{label}](https://solscan.io/tx/{sig})"
    return "—"


def slot_repo(slot: dict, repo: str) -> str:
    return slot.get("issue_repo") or repo


def slot_issue_url(slot: dict, repo: str) -> str:
    url = slot.get("issue_url")
    if isinstance(url, str) and re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/issues/\d+", url):
        return url
    return f"https://github.com/{slot_repo(slot, repo)}/issues/{slot['issue']}"


def slot_issue_label(slot: dict, repo: str) -> str:
    srepo = slot_repo(slot, repo)
    if srepo.lower() != repo.lower():
        return f"{srepo.split('/')[-1]}#{slot['issue']}"
    return f"#{slot['issue']}"


def issue_key_sort(key: str):
    if "#" in key:
        krepo, knum = key.rsplit("#", 1)
        return (1, krepo.lower(), int(knum))
    return (0, "", int(key))


def render_board(ledger: dict) -> str:
    t = totals(ledger)
    repo = ledger.get("repo", "Solizardking/Crust")
    issues = ledger.get("issues", {})
    site = ledger.get("site", "https://bounty.crust.trade")
    channel = ledger.get("payout_channel", "DM @crustlanguage on X")
    deadline = ledger.get("payout_deadline", "TBD")
    synced = ledger.get("synced_at") or "not yet synced"
    lines: list[str] = []
    a = lines.append
    a("# Crust bounty board")
    a("")
    a("<!-- Generated by scripts/sync_bounty_board.py from bounties/ledger.json. Do not edit by hand. -->")
    a("")
    a(f"Live board: **[{site}]({site})** · Payout deadline: **{deadline}** · "
      f"Payout coordination: **{channel}** (private)")
    a("")
    a(f"⭐ **Star and fork [{repo}](https://github.com/{repo}) to support Crust.** "
      f"The [claim page]({site}/claim) enforces the original eligibility terms of each slot. New bounties must disclose any requirements before activation.")
    a("")
    a(f"Last GitHub sync: {synced}")
    a("")
    a("## Pool summary")
    a("")
    a("| Metric | Slots | Amount |")
    a("| --- | ---: | ---: |")
    a(f"| **Total pool** | {t['slots']} | **{fmt_sol(t['total_sol'])}** |")
    a(f"| Available to earn (open, unclaimed) | {t['open_slots']} | {fmt_sol(t['open_sol'])} |")
    a(f"| Claimed / active (in progress or awaiting review) | {t['active_slots']} | {fmt_sol(t['active_sol'])} |")
    a(f"| Accepted, awaiting payout | {t['accepted_slots']} | {fmt_sol(t['accepted_sol'])} |")
    a(f"| Paid out | {t['paid_slots']} | {fmt_sol(t['paid_sol'])} |")
    a("")
    a("Every slot pays **0.25 SOL or the USDC equivalent** on Solana mainnet-beta. "
      f"{fmt_sol(t['committed_unpaid_sol'])} is still committed and unpaid.")
    a("")
    a("## Slots")
    a("")
    a("| Slot | Issue | Bounty | Contributor | Reward | Status | Receipt |")
    a("| --- | --- | --- | --- | --- | --- | --- |")
    order = {"accepted": 0, "active": 1, "open": 2, "paid": 3}
    for s in sorted(ledger["slots"], key=lambda s: (order.get(s["status"], 9), s["issue"], s["slot_id"])):
        stage = STAGE_LABEL.get(s.get("stage") or "", s.get("stage") or "")
        status = STATUS_LABEL[s["status"]] + (f"<br><sub>{stage}</sub>" if stage and s["status"] != "paid" else "")
        a(f"| `{s['slot_id']}` | [{slot_issue_label(s, repo)}]({slot_issue_url(s, repo)}) | "
          f"{md_escape(s['title'])} | {contributor_cell(s)} | {s['reward_label']} | {status} | {receipt_cell(s)} |")
    a("")
    a("## Live GitHub activity")
    a("")
    a("| Issue | State | Comments | Last comment | Linked PRs |")
    a("| --- | --- | ---: | --- | --- |")
    for n in sorted(issues, key=issue_key_sort):
        m = issues[n]
        label = f"#{n}" if "#" not in n else n.rsplit("#", 1)[0].split("/")[-1] + "#" + n.rsplit("#", 1)[1]
        lc = m.get("last_comment")
        last = f"[@{lc['author']}]({lc['url']}) · {lc['created_at']}" if lc else "—"
        prs = ", ".join(
            f"[#{p['number']}]({p['url']}) ({p['state']}{', @' + p['author'] if p.get('author') else ''})"
            for p in m.get("linked_prs") or []
        ) or "—"
        comments = m.get("comments")
        a(f"| [{label} {md_escape(m.get('title'))}]({m.get('url')}) | {m.get('state') or '—'} | "
          f"{comments if comments is not None else '—'} | {last} | {prs} |")
    a("")
    a("Linked PRs are pull requests that GitHub shows as cross-referenced from the issue timeline.")
    a("")
    a("## Slot notes")
    a("")
    for s in sorted(ledger["slots"], key=lambda s: (slot_repo(s, repo).lower() != repo.lower(), s["issue"], s["slot_id"])):
        a(f"- `{s['slot_id']}` ({slot_issue_label(s, repo)}): {s.get('note') or '—'}")
    a("")
    a("## How to claim and get paid")
    a("")
    a("1. **Pick a slot.** Find an open bounty above, or a bounty issue open for activation, and read its scope and acceptance rules.")
    a("2. **Ask for activation first.** Comment on the issue with your plan before you start, so work is not duplicated. A slot counts as claimed only after a maintainer activates it in the issue. "
      "Follow the published terms for the slot; new star and fork requirements are disclosed before activation, not imposed retroactively.")
    a("3. **Submit your work.** Post your reproduction report on the issue, or open a PR against the target branch named in the issue, with exact pins, hashes, commands and honest scope limits.")
    a("4. **Review.** A maintainer reviews the submission and posts acceptance on the issue.")
    a(f"5. **Get paid.** After acceptance, {channel} with your GitHub handle, your Solana receiving address and whether you prefer SOL or USDC. "
      "Never post wallet addresses, keys or seed phrases in a public thread. Nobody from Crust will ever ask you for a fee, deposit or seed phrase.")
    a(f"6. **Receipt.** Once paid, the slot is marked ✅ Paid here with a link to its Solscan transaction. Target payout is by {deadline}.")
    a("")
    a("A merged PR or a posted report is not by itself a payout. Rewards are paid by the sponsor after review; there is no escrow.")
    a("")
    a("---")
    a("")
    a("Maintainers: edit slot status, acceptance and notes in `bounties/ledger.json`, then run "
      "`python3 scripts/sync_bounty_board.py`. The `Bounty board sync` workflow refreshes this page automatically.")
    a("")
    return "\n".join(lines)


def write_if_changed(path: Path, content: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def site_pages() -> dict:
    """Public pages built from the ledger. Call after the ledger is written."""
    return {**build_contributors.outputs()[0], "research.html": build_portal.build(), "research-catalog.json": build_catalog.encoded()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="do not call GitHub; regenerate from the ledger as stored")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY") or None, help="owner/name (default: ledger repo)")
    ap.add_argument("--check", action="store_true", help="offline check: exit 1 if BOUNTIES.md, the site copy or a public page is stale")
    ap.add_argument("--base-ref", default=None, help="git ref holding the base ledger for the duplicate-acceptance guard in --check mode (default: HEAD)")
    ap.add_argument("--json", action="store_true", help="print totals as JSON")
    args = ap.parse_args(argv)

    ledger = load_ledger()
    repo = args.repo or ledger.get("repo", "Solizardking/Crust")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise SystemExit(f"bad repo {repo!r}")

    if not args.offline and not args.check:
        sync_github(ledger, repo)

    ledger_text = json.dumps(ledger, indent=2, ensure_ascii=False) + "\n"
    board_text = render_board(ledger)

    if args.check:
        base_ref = args.base_ref or "HEAD"
        base_ledger = load_ledger_at_ref(base_ref)
        if base_ledger is None:
            if args.base_ref:
                print(f"duplicate-acceptance guard: no ledger readable at {base_ref}", file=sys.stderr)
                return 1
            print("duplicate-acceptance guard: skipped (no base ledger at HEAD)", file=sys.stderr)
        else:
            dup_errors = duplicate_acceptance_errors(base_ledger, ledger)
            if dup_errors:
                for err in dup_errors:
                    print("duplicate acceptance: " + err)
                return 1
        stale = []
        if not BOARD.exists() or BOARD.read_text(encoding="utf-8") != board_text:
            stale.append("BOUNTIES.md")
        if not SITE_COPY.exists() or SITE_COPY.read_text(encoding="utf-8") != ledger_text:
            stale.append("bounty-site/data/ledger.json")
        for name, text in site_pages().items():
            path = ROOT / "site" / name
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                stale.append(f"site/{name}")
        if stale:
            print("stale: " + ", ".join(stale))
            return 1
        print("board up to date")
        return 0

    changed = []
    if write_if_changed(LEDGER, ledger_text):
        changed.append("bounties/ledger.json")
    if write_if_changed(BOARD, board_text):
        changed.append("BOUNTIES.md")
    if write_if_changed(SITE_COPY, ledger_text):
        changed.append("bounty-site/data/ledger.json")
    for name, text in site_pages().items():
        if write_if_changed(ROOT / "site" / name, text):
            changed.append(f"site/{name}")

    t = totals(ledger)
    if args.json:
        print(json.dumps(t, indent=2))
    else:
        print(f"slots={t['slots']} total={fmt_sol(t['total_sol'])} open={t['open_slots']} "
              f"active={t['active_slots']} accepted={t['accepted_slots']} paid={t['paid_slots']}")
        print("changed: " + (", ".join(changed) if changed else "nothing"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
