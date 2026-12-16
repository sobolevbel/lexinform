"""Audit saved delivery evidence and prepare a blinded initiative-level review sample."""

import argparse
import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from lexinform.adapters.primary_projections import PrimaryProjectionReader
from lexinform.adapters.telegram_format import MessageFormatter
from lexinform.models.sejm import POLAND_TZ, consultation_survey_url, process_web_url
from lexinform.primary_projections import ProjectionOwner
from tools.sqlite_snapshot import open_snapshot

RESERVED = {"RPW/35346/2026", "RPW/35635/2026", "RPW/35783/2026"}


def rank(key: str) -> str:
    return hashlib.sha256(f"reader-pilot-v1/{key}".encode()).hexdigest()


def groups(edges: Iterable[tuple[str, str]]) -> dict[str, str]:
    parent: dict[str, str] = {}

    def root(key: str) -> str:
        while key in parent:
            key = parent[key]
        return key

    for a, b in edges:
        left, right = sorted((root(a), root(b)))
        if left != right:
            parent[right] = left
    return {key: root(key) for key in parent}


def evidence(db: sqlite3.Connection) -> dict[str, Any]:
    windows: dict[tuple[int, str], tuple[str, str, str]] = {}
    sent_cards = set()
    undated = set()
    for row in db.execute("""SELECT b.term,b.number,b.submission_json,b.rcl_json FROM bills b
        JOIN publications p USING(term,number) WHERE p.kind='new_bill' AND p.status='sent'"""):
        sub = json.loads(row["submission_json"] or "{}")
        letter = json.loads(row["rcl_json"] or "{}").get("consultation") or {}
        key = letter.get("letter_url") or sub.get("number")
        end = letter.get("deadline") or sub.get("consultation_end")
        address = letter.get("email") or (
            consultation_survey_url(sub["number"]) if sub.get("number") else None
        )
        if key and address and not end and (letter or sub.get("consultation_start")):
            undated.add(key)
        if key and address and end:
            windows[row["term"], row["number"]] = (key, end, address)
            sent_cards.add((key, end))
    rows = db.execute("""SELECT id,term,number,kind,sent_at,delivery_json FROM publications
        WHERE status='sent' AND sent_at IS NOT NULL AND julianday(created_at)<=julianday(sent_at)
        ORDER BY sent_at,id""")
    seen = set()
    actions = []
    missing = 0
    formats = [MessageFormatter(lang) for lang in ("ru", "en")]
    for row in rows:
        plan = json.loads(row["delivery_json"] or "{}")
        body = plan.get("rendered_text") or ""
        if not body:
            missing += 1
            continue
        found = windows.get((row["term"], row["number"]))
        if not found:
            continue
        key, end, address = found
        deadline = datetime.fromisoformat(end).date()
        if (
            (key, end) in seen
            or address not in body
            or not any(
                re.search(r"(?<!\d)" + re.escape(fmt.fmt_date(deadline)) + r"(?!\d)", body)
                for fmt in formats
            )
        ):
            continue
        seen.add((key, end))
        sent = datetime.fromisoformat(row["sent_at"]).astimezone(POLAND_TZ).date()
        actions.append(
            dict(
                publication=row["id"],
                number=row["number"],
                kind=row["kind"],
                edit=plan.get("edit_message_id") is not None,
                end=end,
                days_left=(deadline - sent).days,
            )
        )
    return {
        "first_retained_address_and_date": actions,
        "missing_rendered_text": missing,
        "undated_windows": sorted(undated),
        "known_card_windows": len(sent_cards),
        "unmatched_card_windows": len(sent_cards - seen),
    }


def operations(db: sqlite3.Connection) -> dict[str, Any]:
    checks: dict[str, str] = {}
    latest: dict[str, str] = {}
    for row in db.execute("""SELECT started_at,report_json FROM runs
            WHERE mode='run' AND finished_at IS NOT NULL ORDER BY started_at"""):
        report = json.loads(row["report_json"] or "{}")
        for name, complete in report.get("discovery_sources", {}).items():
            if complete:
                latest[name] = row["started_at"]
        if report.get("discovery_ok"):
            checks["joint"] = row["started_at"]
    reference = db.execute("SELECT max(finished_at) FROM runs").fetchone()[0]
    stale = [
        dict(row)
        for row in db.execute(
            """
        SELECT s.term,s.number,s.aspect,s.last_success_at,s.last_attempt_at,s.failures,
          round((julianday(?) - julianday(s.last_success_at))*24,1) AS age_hours,
          CASE s.aspect WHEN 'act' THEN 'ELI' WHEN 'process' THEN 'Sejm'
            ELSE s.aspect END AS source,
          coalesce(json_extract(b.rcl_json,'$.consultation.deadline'),
                   json_extract(b.submission_json,'$.consultation_end')) AS deadline
        FROM source_checks s JOIN bills b USING(term,number)
        WHERE s.last_success_at IS NULL OR s.last_attempt_at>s.last_success_at
        ORDER BY deadline IS NULL,deadline,s.last_attempt_at""",
            (reference,),
        )
    ]
    waiting = [
        dict(row)
        for row in db.execute("""
        SELECT w.key,w.next_at,coalesce(p.status,'no_update') AS original
        FROM document_work w LEFT JOIN publications p
          ON p.status_change_id=json_extract(w.work_json,'$.change_id')
          AND p.kind='status_update' AND (p.term,p.number)=(w.term,w.number)
        WHERE w.state='waiting' AND w.key LIKE 'amendments/%' ORDER BY w.next_at,w.key""")
    ]
    deliveries = [
        dict(row)
        for row in db.execute("""
        SELECT p.id,p.number,p.kind,p.status,p.created_at,p.attempts,
        json_extract(p.delivery_json,'$.destination') AS destination,
        l.owner_publication_id AS approved_part
        FROM publications p LEFT JOIN digest_event_links l ON l.source_publication_id=p.id
        WHERE p.status IN ('failed','pending','unknown','queued') ORDER BY p.created_at,p.id""")
    ]
    coverage = []
    for row in db.execute("""SELECT id,delivery_json FROM publications
            WHERE kind='digest' AND status='sent' ORDER BY id"""):
        plan = json.loads(row["delivery_json"] or "{}")
        events = plan.get("digest_event_ids") or []
        if not events:
            continue
        shown = plan.get("digest_mentioned_ids")
        coverage.append(
            dict(
                publication=row["id"],
                covered=len(events),
                mentioned=len(shown) if shown is not None else None,
                without_line=len(events) - len(shown) if shown is not None else None,
            )
        )
    return {
        "digest_coverage": coverage,
        "as_of": reference,
        "last_complete": checks | latest,
        "checks_without_recent_success": stale,
        "amendments": waiting,
        "open_deliveries": deliveries,
    }


def pilot(
    db: sqlite3.Connection, index: dict[str, Any], raw: list[dict[str, Any]]
) -> dict[str, Any]:
    term = index["term"]
    rows = db.execute("SELECT * FROM bills WHERE term=? ORDER BY number", (term,)).fetchall()
    edges = []
    for row in rows:
        sub = json.loads(row["submission_json"] or "{}")
        for alias in (row["linked_number"], sub.get("number"), sub.get("print_number")):
            if alias:
                edges.append((row["number"], str(alias)))
    for key, item in index["entities"].items():
        if key.startswith("druk:"):
            for name in ("rcl", "rpw"):
                if alias := item.get(name):
                    edges.append((key[5:], alias.replace("rcl:", "RCL/").removeprefix("rpw:")))
    for sub in raw:
        if sub.get("term") == term and sub.get("print") and sub.get("number"):
            edges.append((sub["number"], str(sub["print"])))
    links = groups(edges)
    excluded = {links.get(n, n) for n in RESERVED}
    known = {links.get(r["number"], r["number"]) for r in rows}
    cards = {
        r[0]
        for r in db.execute(
            "SELECT number FROM publications WHERE term=? AND kind='new_bill' AND status='sent'",
            (term,),
        )
    }
    pool: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    reader = PrimaryProjectionReader(db)
    for row in rows:
        number = row["number"]
        group = links.get(number, number)
        if group in excluded:
            continue
        label = ""
        if row["status"] == "skipped_text_prefilter":
            reason = row["last_error"] or ""
            for phrase, name in (
                ("no keyword hits", "zero"),
                ("weak patterns only", "weak"),
                ("under the threshold", "threshold"),
            ):
                if phrase in reason:
                    label = name
        elif number in cards:
            label = "published"
        elif row["status"] == "analyzed" and row["analysis_json"]:
            analysis = json.loads(
                reader.materialize(
                    "analysis_json",
                    row["analysis_json"],
                    ProjectionOwner(term, number),
                    row["analysis_generation"],
                    owner_unlinked=row["linked_number"] is None,
                )
            )
            if (analysis.get("analysis") or {}).get("score") == 2:
                label = "score2"
        if label:
            pool[label].append((group, number, row["title"]))
    for sub in raw:
        if sub.get("term") != term or sub.get("submissionType") != "BILL" or not sub.get("number"):
            continue
        number = sub["number"]
        group = links.get(number, number)
        if group not in known | excluded:
            pool["absent"].append((group, number, sub["title"]))
    selected: dict[str, str] = {}
    review = []
    for label in ("published", "score2", "weak", "threshold", "zero", "absent"):
        count = 0
        for group, number, title in sorted(pool[label], key=lambda item: rank(item[1])):
            if group in selected:
                continue
            selected[group] = label
            review.append(
                dict(
                    id=rank(group),
                    term=term,
                    number=number,
                    title=title,
                    source_url=process_web_url(term, number),
                    source=None,
                    article=None,
                    affected=None,
                    action=None,
                    deadline=None,
                    exceptions=None,
                    relevant=None,
                    reviewer=None,
                )
            )
            count += 1
            if count == (20 if label == "published" else 30):
                break
    return {
        "review": sorted(review, key=lambda item: item["id"]),
        "key": {rank(k): v for k, v in selected.items()},
        "population_rows": {label: len(items) for label, items in pool.items()},
        "selected": dict(Counter(selected.values())),
    }


def score(report: dict[str, Any], reviews: list[dict[str, Any]]) -> dict[str, Any]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    pending = set(report["key"])
    for row in reviews:
        identity = row["id"]
        if identity not in pending:
            raise ValueError("Duplicate or unknown review")
        pending.remove(identity)
        group = report["key"][identity]
        if row.get("relevant") is None:
            counts[group]["pending"] += 1
            continue
        if not isinstance(row["relevant"], bool) or not all(
            isinstance(row.get(name), str) and row[name].strip()
            for name in ("source", "article", "reviewer")
        ):
            raise ValueError("Verdicts require a boolean, a source, a locator and a reviewer")
        counts[group]["relevant" if row["relevant"] else "irrelevant"] += 1
    if pending:
        raise ValueError("Incomplete review file")
    return {key: dict(value) for key, value in sorted(counts.items())}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--answers", type=Path)
    parser.add_argument("database", type=Path)
    parser.add_argument("corpus", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    index = json.loads((args.corpus / "INDEX.json").read_bytes())
    raw = (args.corpus / index["source_snapshots"]["sejm_bills"]).read_bytes()
    with open_snapshot(args.database) as snapshot:
        report = pilot(snapshot.connection, index, json.loads(raw))
        report.update(evidence(snapshot.connection))
        report.update(operations(snapshot.connection))
        report.update(
            database_sha256=snapshot.sha256,
            raw_sha256=hashlib.sha256(raw).hexdigest(),
            index_date=index["generated"],
            index_sha256=hashlib.sha256((args.corpus / "INDEX.json").read_bytes()).hexdigest(),
        )
        if not snapshot.unchanged():
            raise ValueError("Database changed during audit")
    if args.answers:
        answers = json.loads(args.answers.read_bytes())
        expected = {
            row["id"]: (row["term"], row["number"], row["title"]) for row in report["review"]
        }
        if any(
            expected.get(row["id"]) != (row["term"], row["number"], row["title"]) for row in answers
        ):
            raise ValueError("Review does not match this sample")
        report["review_counts"] = score(report, answers)
    args.output.mkdir(parents=True, exist_ok=False)
    for name, value in (("review", report.pop("review")), ("audit", report)):
        (args.output / f"{name}.json").write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    main()
