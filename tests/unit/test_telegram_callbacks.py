import pytest

from app.telegram.callbacks import CallbackAction, parse_callback


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("e:12:y", CallbackAction("email", 12, "enquiry")),
        ("e:12:n", CallbackAction("email", 12, "not_enquiry")),
        ("c:34:u", CallbackAction("comparison", 34, "use")),
        ("p:34:u", CallbackAction("product_option", 34, "use")),
        ("o:34:5", CallbackAction("product_options", 34, "page", (5,))),
        ("o:34:0", CallbackAction("product_options", 34, "page", (0,))),
        ("v:34:5", CallbackAction("web_options", 34, "page", (5,))),
        ("c:34:x", CallbackAction("comparison", 34, "unselect")),
        ("b:34:u", CallbackAction("combined_quote", 34, "use")),
        ("w:34:r", CallbackAction("web_offer", 34, "review")),
        ("w:34:u", CallbackAction("web_offer", 34, "use")),
        ("w:34:x", CallbackAction("web_offer", 34, "unselect")),
        ("i:34:s:2", CallbackAction("supplier_upload", 34, "supplier", (2,))),
        ("i:34:c:4", CallbackAction("supplier_upload", 34, "confirm", (4,))),
        ("i:34:h:2:3:4", CallbackAction("supplier_upload", 34, "column", (2, 3, 4))),
        ("i:34:x", CallbackAction("supplier_upload", 34, "cancel")),
        ("q:56:a", CallbackAction("quote_version", 56, "approve")),
        ("q:56:r", CallbackAction("quote_version", 56, "reject")),
    ],
)
def test_compact_callback_payloads(payload, expected) -> None:
    assert parse_callback(payload) == expected


@pytest.mark.parametrize(
    "payload", ["", "e:x:y", "e:1:a", "unknown:1:y", "e:1:y:extra", "i:1:c", "i:1:c:-1", "i:1:h:0:1:2:3",
                "v:1:-5", "o:1:-5", "o:1:2", "o:1:5:10", "o:0:5", "o:1:x"]
)
def test_malformed_callbacks_are_rejected(payload) -> None:
    with pytest.raises(ValueError, match="callback"):
        parse_callback(payload)
