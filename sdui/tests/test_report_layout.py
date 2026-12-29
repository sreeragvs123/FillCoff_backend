from sdui.validator import validate


def test_report_shell_compatibility():
    assert validate("screen", {"type": "report_page"}) == (2, [])
    tree = {"type": "report_page", "show_orders": False, "card_columns": 1}
    assert validate("screen", {"type": "scaffold", "body": tree}) == (3, [])


def test_report_invalid_options():
    for cols in (True, 0, 3, "1", 1.5):
        assert validate("screen", {"type": "report_page", "card_columns": cols})[1]
    for flag in (None, 0, "false"):
        assert validate("screen", {"type": "report_page", "show_sales": flag})[1]
    assert validate("screen", {"type": "report_page", "show_export": False,
                               "show_payment_breakdown": False, "show_recent_orders": False,
                               "show_orders": False, "show_items_sold": False, "show_sales": False})[1]
