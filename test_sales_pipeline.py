"""Unit tests for sales_pipeline.py's pure functions, against hand-built fixtures."""

from __future__ import annotations

import csv
from pathlib import Path

from sales_pipeline import (
    check_sku_thresholds,
    check_total_threshold,
    count_by_sku,
    count_distinct_orders,
    evaluate_1h,
    evaluate_4h,
    load_orders_csv,
    map_to_our_sku,
    run_1h_check,
    run_4h_check,
)


def write_csv(path: Path, rows: list[list[str]]) -> Path:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["OrderId", "B", "C", "SupplierSku", "E", "F", "G", "H", "I", "J"])
        writer.writerows(rows)
    return path


def test_load_orders_csv_reads_order_id_and_supplier_sku(tmp_path):
    path = write_csv(tmp_path / "orders.csv", [
        ["O1", "", "", "SUP-1", "", "", "", "", "", ""],
        ["O2", "", "", "SUP-2", "", "", "", "", "", ""],
    ])
    rows = load_orders_csv(path)
    assert rows == [
        {"order_id": "O1", "supplier_sku": "SUP-1"},
        {"order_id": "O2", "supplier_sku": "SUP-2"},
    ]


def test_map_to_our_sku_unmatched_rows_get_blank():
    rows = [{"order_id": "O1", "supplier_sku": "SUP-1"}, {"order_id": "O2", "supplier_sku": "UNKNOWN"}]
    mapped = map_to_our_sku(rows, {"SUP-1": "OUR-1"})
    assert mapped[0]["our_sku"] == "OUR-1"
    assert mapped[1]["our_sku"] == ""


def test_count_by_sku():
    rows = [{"our_sku": "A"}, {"our_sku": "A"}, {"our_sku": "B"}]
    assert count_by_sku(rows) == {"A": 2, "B": 1}


def test_count_distinct_orders_dedupes_by_order_id():
    rows = [{"order_id": "O1"}, {"order_id": "O1"}, {"order_id": "O2"}]
    assert count_distinct_orders(rows) == 2


# Buckets mirror the real sheet: the higher threshold's recipients include
# two extra Zapier SMS/phone-call trigger addresses the lower one doesn't.
EMAIL_ONLY = ["alice@example.com", "bob@example.com"]
EMAIL_PLUS_SMS = EMAIL_ONLY + ["sms@zapiermail.com", "call@zapiermail.com"]
SKU_BUCKETS = [
    {"sku_threshold": 3, "total_threshold": 40, "recipients": EMAIL_ONLY},
    {"sku_threshold": 6, "total_threshold": 45, "recipients": EMAIL_PLUS_SMS},
]


def test_check_sku_thresholds_removes_after_higher_match_and_uses_that_buckets_recipients():
    # SKU A (count 10) should only be flagged under the 6-threshold bucket,
    # not re-flagged again under the 3-threshold bucket -- and use the
    # 6-threshold bucket's own (SMS-including) recipients, not shared ones.
    counts = {"A": 10, "B": 4, "C": 2}
    results = check_sku_thresholds(counts, SKU_BUCKETS, exceptions=set())
    assert results == [
        (6, EMAIL_PLUS_SMS, [("A", 10)]),
        (3, EMAIL_ONLY, [("B", 4)]),
    ]


def test_check_sku_thresholds_skips_exceptions():
    counts = {"A": 10, "EXC": 10}
    buckets = [{"sku_threshold": 6, "total_threshold": 45, "recipients": EMAIL_PLUS_SMS}]
    results = check_sku_thresholds(counts, buckets, exceptions={"EXC"})
    assert results == [(6, EMAIL_PLUS_SMS, [("A", 10)])]


def test_check_total_threshold_highest_match_wins_with_its_own_recipients():
    buckets = [
        {"sku_threshold": 3, "total_threshold": 40, "recipients": EMAIL_ONLY},
        {"sku_threshold": 6, "total_threshold": 45, "recipients": EMAIL_PLUS_SMS},
    ]
    assert check_total_threshold(50, buckets) == (45, EMAIL_PLUS_SMS)
    assert check_total_threshold(42, buckets) == (40, EMAIL_ONLY)
    assert check_total_threshold(10, buckets) is None


def test_run_1h_check_sends_sku_and_total_alerts_and_deletes_file(tmp_path):
    path = write_csv(tmp_path / "Orders Last 1 hour.csv", [
        [f"O{i}", "", "", "SUP-1", "", "", "", "", "", ""] for i in range(10)
    ])
    sent = []
    config = {"1h": [{"sku_threshold": 3, "total_threshold": 5, "recipients": EMAIL_ONLY}]}

    def fake_send_alert(subject, body, *, to, html_body=None):
        sent.append((subject, body, to))

    run_1h_check(path, {"SUP-1": "OUR-1"}, config, exceptions=set(), send_alert=fake_send_alert)

    assert not path.exists()  # 1h file is deleted after processing
    subjects = [s for s, _, _ in sent]
    assert any(s.startswith("[SKU TH]") and "last hour CA Sales" in s for s in subjects)  # per-SKU alert
    assert any(s.startswith("[Order TH]") and "last 1 hour CA Sales - Orders (Total:" in s for s in subjects)  # total alert
    assert all(to == EMAIL_ONLY for _, _, to in sent)


def test_run_1h_check_crossing_higher_threshold_includes_sms_recipients(tmp_path):
    path = write_csv(tmp_path / "Orders Last 1 hour.csv", [
        [f"O{i}", "", "", "SUP-1", "", "", "", "", "", ""] for i in range(7)
    ])
    sent = []
    config = {"1h": SKU_BUCKETS}

    run_1h_check(
        path, {"SUP-1": "OUR-1"}, config, exceptions=set(),
        send_alert=lambda subject, body, *, to, html_body=None: sent.append((subject, body, to)),
    )

    sku_alert = next(s for s in sent if s[0].startswith("[SKU TH]") and "last hour" in s[0])
    assert "[HIGH]" in sku_alert[0]  # 7 >= 6-threshold bucket -> HIGH severity
    assert sku_alert[2] == EMAIL_PLUS_SMS  # ...and SMS/call addresses included


def test_run_4h_check_does_not_delete_file(tmp_path):
    path = write_csv(tmp_path / "Orders Last 4 hours.csv", [
        ["O1", "", "", "SUP-1", "", "", "", "", "", ""],
    ])
    config = {"4h": []}

    run_4h_check(path, {"SUP-1": "OUR-1"}, config, exceptions=set(), send_alert=lambda *a, **k: None)

    assert path.exists()  # 4h file is NOT deleted, matching ReadLast4Hours


# evaluate_1h/evaluate_4h are the pure cores run_1h_check/run_4h_check
# delegate to -- these exercise them directly with API-shaped rows (no
# CSV file at all), matching how ca_orders_client.fetch_recent_order_rows
# feeds them in run_sales_alerts.py.

def test_evaluate_1h_sends_sku_and_total_alerts_from_rows_directly():
    rows = [{"order_id": f"O{i}", "supplier_sku": "SUP-1"} for i in range(10)]
    sent = []
    config = {"1h": [{"sku_threshold": 3, "total_threshold": 5, "recipients": EMAIL_ONLY}]}

    evaluate_1h(
        rows, {"SUP-1": "OUR-1"}, config, exceptions=set(),
        send_alert=lambda subject, body, *, to, html_body=None: sent.append((subject, body, to)),
    )

    subjects = [s for s, _, _ in sent]
    assert any(s.startswith("[SKU TH]") and "last hour CA Sales" in s for s in subjects)
    assert any(s.startswith("[Order TH]") and "last 1 hour CA Sales - Orders (Total:" in s for s in subjects)
    assert all(to == EMAIL_ONLY for _, _, to in sent)


def test_evaluate_4h_sends_sku_and_total_alerts_from_rows_directly():
    rows = [{"order_id": f"O{i}", "supplier_sku": "SUP-1"} for i in range(25)]
    sent = []
    config = {"4h": [{"sku_threshold": 10, "total_threshold": 20, "recipients": EMAIL_ONLY}]}

    evaluate_4h(
        rows, {"SUP-1": "OUR-1"}, config, exceptions=set(),
        send_alert=lambda subject, body, *, to, html_body=None: sent.append((subject, body, to)),
    )

    subjects = [s for s, _, _ in sent]
    assert any(s.startswith("[SKU TH]") and "last 4 hours CA Sales" in s for s in subjects)


def test_evaluate_1h_sends_html_body_alongside_text():
    rows = [{"order_id": f"O{i}", "supplier_sku": "SUP-1", "title": "Widget", "quantity": 1, "unit_price": 5.0}
            for i in range(10)]
    sent = []
    config = {"1h": [{"sku_threshold": 3, "total_threshold": 5, "recipients": EMAIL_ONLY}]}

    evaluate_1h(
        rows, {"SUP-1": "OUR-1"}, config, exceptions=set(),
        send_alert=lambda subject, body, *, to, html_body=None: sent.append((subject, html_body)),
    )

    assert all(html is not None and "<html" in html for _, html in sent)
    sku_alert_html = next(html for subject, html in sent if subject.startswith("[SKU TH]") and "last hour" in subject)
    assert "OUR-1" in sku_alert_html  # the flagged SKU appears in the HTML table
    assert "Widget" in sku_alert_html  # product name/title shown
    assert "£50.00" in sku_alert_html  # sales value (10 orders x 1 qty x £5.00)
    total_alert_html = next(html for subject, html in sent if "(Total:" in subject)
    assert "Total" in total_alert_html


def test_evaluate_1h_sku_alert_shows_channel_breakdown():
    rows = (
        [{"order_id": f"O{i}", "supplier_sku": "SUP-1", "title": "Widget", "quantity": 1,
          "unit_price": 5.0, "channel": "Amazon UK"} for i in range(7)]
        + [{"order_id": f"O{i}", "supplier_sku": "SUP-1", "title": "Widget", "quantity": 1,
            "unit_price": 5.0, "channel": "Temu UK"} for i in range(7, 10)]
    )
    sent = []
    config = {"1h": [{"sku_threshold": 3, "total_threshold": 5, "recipients": EMAIL_ONLY}]}

    evaluate_1h(
        rows, {"SUP-1": "OUR-1"}, config, exceptions=set(),
        send_alert=lambda subject, body, *, to, html_body=None: sent.append((subject, body, html_body)),
    )

    sku_alert = next((s, b, h) for s, b, h in sent if s.startswith("[SKU TH]") and "last hour" in s)
    _, text_body, html_body = sku_alert
    assert "Amazon UK (7)" in html_body
    assert "Temu UK (3)" in html_body
    assert "Amazon UK (7)" in text_body  # plain-text fallback also shows channel breakdown


def test_evaluate_1h_no_rows_sends_no_alerts():
    sent = []
    config = {"1h": SKU_BUCKETS}
    evaluate_1h([], {}, config, exceptions=set(), send_alert=lambda *a, **k: sent.append(a))
    assert sent == []


def test_alert_items_and_body_include_online_sku():
    from sales_pipeline import _aggregate_sku_stats, _sku_breach_items, _format_sku_alert_body
    rows = [
        {"order_id": "1", "supplier_sku": "AMZ-1", "our_sku": "OUR-1", "title": "Blue Widget"},
        {"order_id": "2", "supplier_sku": "EBY-1", "our_sku": "OUR-1", "title": "Blue Widget"},
    ]
    items = _sku_breach_items([("OUR-1", 2)], _aggregate_sku_stats(rows))
    assert items[0]["online_sku"] == "AMZ-1, EBY-1"
    assert "Blue Widget	OUR-1	AMZ-1, EBY-1" in _format_sku_alert_body(1, items)


def test_fba_online_skus_are_ignored_in_sku_and_total_counts():
    from sales_pipeline import evaluate_4h
    rows = [{"order_id": f"F{i}", "supplier_sku": "FBARIOPAU02(AB)"} for i in range(30)]
    rows += [{"order_id": "R1", "supplier_sku": "REAL-1"}]
    sent = []
    config = {"4h": [{"sku_threshold": 3, "total_threshold": 5, "recipients": EMAIL_ONLY}]}
    evaluate_4h(rows, {"REAL-1": "OUR-1"}, config, set(),
                lambda subject, body, *, to, html_body=None: sent.append(subject))
    assert sent == []  # 30 FBA orders neither trip the SKU nor the total threshold


def test_alerts_sent_once_per_slot(tmp_path):
    import datetime
    import alert_state
    from sales_pipeline import evaluate_1h
    config = {"1h": [{"sku_threshold": 3, "total_threshold": 999, "recipients": ["a@x"]}], "4h": []}
    rows = [{"order_id": f"O{i}", "supplier_sku": "ON1"} for i in range(3)]
    sent = []
    send = lambda subject, body, **k: sent.append(subject)  # noqa: E731
    end = datetime.datetime(2026, 11, 20, 13)
    path = tmp_path / "s.json"
    for _ in range(2):  # same slot re-checked
        st = alert_state.AlertState(alert_state.slot_key("1h", end), path)
        evaluate_1h(rows, {"ON1": "OUR1"}, config, set(), send, alert_state=st)
    assert len(sent) == 1
    st = alert_state.AlertState(alert_state.slot_key("1h", end + datetime.timedelta(hours=1)), path)
    evaluate_1h(rows, {"ON1": "OUR1"}, config, set(), send, alert_state=st)
    assert len(sent) == 2  # next hourly slot alerts again


def test_4h_slot_blocks():
    import datetime
    import alert_state
    keys = {alert_state.slot_key("4h", datetime.datetime(2026, 11, 20, h)) for h in (10, 11, 12, 13)}
    assert keys == {"4h@2026-11-20T09"}  # block 09-13
    assert alert_state.slot_key("4h", datetime.datetime(2026, 11, 20, 14)) == "4h@2026-11-20T13"
    assert alert_state.slot_key("4h", datetime.datetime(2026, 11, 20, 1)) == "4h@2026-11-19T21"  # block 21-01


def test_alert_state_instances_do_not_overwrite_each_other(tmp_path):
    import alert_state
    path = tmp_path / "s.json"
    a = alert_state.AlertState("4h@x", path)
    b = alert_state.AlertState("4h@x", path)
    a.mark("sku", "S1", 10)
    b.mark("total", "all", 120)
    c = alert_state.AlertState("4h@x", path)
    assert not c.is_new("sku", "S1", 10) and not c.is_new("total", "all", 120)


def test_alert_subjects_show_window_range():
    from sales_pipeline import evaluate_1h, evaluate_4h
    cfg = {"1h": [{"sku_threshold": 3, "total_threshold": 2, "recipients": ["a@x"]}],
           "4h": [{"sku_threshold": 3, "total_threshold": 2, "recipients": ["a@x"]}]}
    rows = [{"order_id": f"O{i}", "supplier_sku": "ON1"} for i in range(3)]
    sent = []
    send = lambda subject, body, **k: sent.append((subject, k.get("html_body", "")))  # noqa: E731
    evaluate_1h(rows, {"ON1": "OUR1"}, cfg, set(), send, window_range="13:00-14:00")
    evaluate_4h(rows, {"ON1": "OUR1"}, cfg, set(), send, window_range="08:00-12:00")
    assert [s for s, _ in sent] == [
        "[SKU TH] [HIGH] 13:00-14:00 CA Sales - Orders [1h]",
        "[Order TH] [HIGH] 13:00-14:00 CA Sales - Orders (Total: 3) [1h]",
        "[SKU TH] [HIGH] 08:00-12:00 CA Sales - Orders [4h]",
        "[Order TH] [HIGH] 08:00-12:00 CA Sales - Orders (Total: 3) [4h]",
    ]
    assert "UTC" not in "".join(s + h for s, h in sent)
    assert "Orders 08:00-12:00 -- SKU threshold breach" in sent[2][1]
    sent.clear()
    evaluate_1h(rows, {"ON1": "OUR1"}, cfg, set(), send)  # no range: unchanged wording
    assert sent[0][0] == "[SKU TH] [HIGH] last hour CA Sales - Orders [1h]"
