"""Keep catalogue vocabulary examples bounded without changing retrieval inputs."""
import re


def reference_terms(message):
    """Index whole model tokens, including codes adjacent to Thai words."""
    message = message.casefold()
    words = list(re.finditer(r"[a-z0-9]+(?:[./#_+\-][a-z0-9]+)*", message))
    terms = set()
    for index, word in enumerate(words):
        phrase = word.group()
        terms.add(phrase)
        end = word.end()
        for following in words[index + 1:index + 8]:
            if not message[end:following.start()].isspace():
                break
            phrase += " " + following.group()
            terms.add(phrase)
            end = following.end()
    return terms


def mentions_reference(query, value):
    value = str(value or "").strip().casefold()
    return bool(value and value in query and re.search(
        r"(?<![a-z0-9_./#-])" + re.escape(value) + r"(?![a-z0-9_/#-]|\.[a-z0-9])", query))


def prompt_catalogue_context(context, message):
    query = message.casefold()
    def mentioned(value):
        return mentions_reference(query, value)
    definitions = context.get("attribute_definitions", {})
    keys = sorted(context.get("attribute_values", {}), key=lambda key: not any(mentioned(value) for value in
        (key, key.replace("_", " "), definitions.get(key, {}).get("label_en"), definitions.get(key, {}).get("label_th"))))[:30]
    examples = {}
    for key in keys:
        ranked = sorted(context["attribute_values"][key], key=lambda value: not mentioned(value))
        examples[key] = [str(value)[:256] for value in ranked[:10]]
    references = context.get("product_references", [])
    relevant = [row for row in references if any(mentioned(alias) for alias in row.get('matched_aliases', [])) or any(mentioned(row.get(key)) for key in
                ("sku_normalized", "manufacturer_part_number", "model"))]
    return {**context, "attribute_values": examples,
            "attribute_definitions": {key: definitions[key] for key in keys if key in definitions},
            "product_references": relevant + [row for row in references if row not in relevant][:20],
            "attribute_values_are_examples": True,
            "catalogue_guidance": "Examples are partial vocabulary hints. Extract customer requirements even when absent from these examples."}
