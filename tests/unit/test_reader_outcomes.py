import json
import sqlite3
from contextlib import closing

import pytest
from tools.reader_outcomes import evidence, groups, pilot, score


def test_linked_entities_stay_together_in_any_order() -> None:
    edges = [("RPW/2/2026", "12"), ("RCL/3", "WPL/UD4"), ("12", "RCL/3")]
    assert groups(edges) == groups(reversed(edges))
    assert set(groups(edges).values()) == {"12"}


def test_pilot_hides_labels_and_excludes_reserved_aliases() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
        CREATE TABLE bills(term, number, submission_json, linked_number, status, last_error, title);
        CREATE TABLE publications(term, number, kind, status);
        INSERT INTO bills VALUES (10,'11',NULL,NULL,'skipped_text_prefilter','no keyword hits','A');
        INSERT INTO bills VALUES (10,'12',NULL,NULL,'skipped_text_prefilter','no keyword hits','B');
        """)
        index = {"term": 10, "entities": {"druk:11": {"rpw": "rpw:RPW/35346/2026"}}}
        raw = [
            {
                "term": 10,
                "number": "RPW/1/2026",
                "print": "12",
                "submissionType": "BILL",
                "title": "B",
            }
        ]
        report = pilot(db, index, raw)
        assert report["selected"] == {"zero": 1}
        assert report["review"][0]["number"] == "12"
        assert "zero" not in report["review"][0].values()


def test_only_count_address_with_matching_date_and_separate_edits() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
        CREATE TABLE bills(term,number,submission_json,rcl_json);
        CREATE TABLE publications(id,term,number,kind,status,created_at,sent_at,delivery_json);
        INSERT INTO bills VALUES(10,'RPW/1/2026',
            '{"number":"RPW/1/2026","consultation_end":"2026-12-03"}',NULL);
        """)
        url = "https://opiniowanie.sejm.gov.pl/RPW-1-2026"
        for identity, body in enumerate((url, f"{url} 13 дек 2026", f"{url} 3 дек 2026")):
            plan = json.dumps({"rendered_text": body, "edit_message_id": 9 if identity else None})
            db.execute(
                """INSERT INTO publications VALUES (?,10,'RPW/1/2026',?,'sent',
                       '2026-12-01','2026-12-01T23:30:00Z',?)""",
                (identity, "message_part" if identity else "new_bill", plan),
            )
        result = evidence(db)
        assert result["unmatched_card_windows"] == 0
        (row,) = result["first_retained_address_and_date"]
        assert row["publication"] == 2 and row["edit"] and row["days_left"] == 1


def test_verdict_requires_a_reviewer_and_evidence() -> None:
    report = {"key": {"a": "weak"}}
    assert score(report, [{"id": "a"}]) == {"weak": {"pending": 1}}
    with pytest.raises(ValueError, match="Verdicts"):
        score(report, [{"id": "a", "relevant": True}])
    row = {
        "id": "a",
        "relevant": True,
        "article": "art. 2",
        "source": "project",
        "reviewer": "editor",
    }
    assert score(report, [row]) == {"weak": {"relevant": 1}}
    with pytest.raises(ValueError, match="Duplicate"):
        score(report, [row, row])
