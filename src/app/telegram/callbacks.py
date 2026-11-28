from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CallbackAction:
    entity: str
    entity_id: int
    action: str
    arguments: tuple[int, ...] = ()


_ACTIONS = {
    ("p", "u"): ("product_option", "use"),
    ("e", "y"): ("email", "enquiry"),
    ("e", "n"): ("email", "not_enquiry"),
    ("c", "u"): ("comparison", "use"),
    ("c", "x"): ("comparison", "unselect"),
    ("b", "u"): ("combined_quote", "use"),
    ("n", "u"): ("enquiry_quote", "use"),
    ("n", "m"): ("manual_quote", "open"),
    ("n", "s"): ("enquiry_requirements", "show"),
    ("w", "r"): ("web_offer", "review"),
    ("w", "a"): ("web_offer", "add"),
    ("w", "u"): ("web_offer", "use"),
    ("w", "x"): ("web_offer", "unselect"),
    ("q", "a"): ("quote_version", "approve"),
    ("q", "r"): ("quote_version", "reject"),
}


def parse_callback(payload: str) -> CallbackAction:
    parts = payload.split(":")
    if parts[0] in {"o", "v"}:
        try:
            comparison_id, offset = map(int, parts[1:])
            if comparison_id <= 0 or offset < 0 or offset % 5:
                raise ValueError()
        except ValueError:
            raise ValueError("invalid product page callback") from None
        return CallbackAction("product_options" if parts[0] == "o" else "web_options", comparison_id, "page", (offset,))
    if parts[0] == "i":
        actions = {"s": ("supplier", 1), "n": ("new_supplier", 0), "x": ("cancel", 0),
                   "c": ("confirm", 1), "t": ("table", 2), "m": ("mapping", 2), "h": ("column", 3),
                   "v": ("test_cost", 1)}
        try:
            action, count = actions[parts[2]]
            upload_id, *arguments = [int(parts[1]), *map(int, parts[3:])]
            if len(arguments) != count or upload_id <= 0 or any(v < 0 for v in arguments):
                raise ValueError()
        except (KeyError, IndexError, ValueError):
            raise ValueError("invalid import callback payload") from None
        return CallbackAction("supplier_upload", upload_id, action, tuple(arguments))
    if len(parts) != 3 or (parts[0], parts[2]) not in _ACTIONS:
        raise ValueError("invalid callback payload")
    try:
        entity_id = int(parts[1])
    except ValueError as exc:
        raise ValueError("invalid callback entity ID") from exc
    if entity_id <= 0:
        raise ValueError("invalid callback entity ID")
    entity, action = _ACTIONS[(parts[0], parts[2])]
    return CallbackAction(entity, entity_id, action)
