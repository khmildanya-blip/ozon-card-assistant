"""Small Ozon Seller API helpers used by the card generation pipeline."""
from typing import Any, Awaitable, Callable


async def get_category_attributes(ozon_request: Callable[..., Awaitable[dict]], category: dict) -> list:
    response = await ozon_request(
        "attribute",
        {
            "description_category_id": int(category["description_category_id"]),
            "type_id": int(category["type_id"]),
            "language": "RU",
        },
    )
    result = response.get("result", [])
    if isinstance(result, dict):
        result = result.get("attributes", [])
    return result if isinstance(result, list) else []


async def get_dictionary_values(
    ozon_request: Callable[..., Awaitable[dict]], category: dict, attributes: list
) -> dict:
    """Fetch dictionary values for attributes explicitly marked as dictionary-backed."""
    dictionaries = {}
    for attribute in attributes:
        attribute_id = attribute.get("id", attribute.get("attribute_id"))
        dictionary_id = attribute.get("dictionary_id")
        if attribute_id is None or not dictionary_id:
            continue
        response = await ozon_request(
            "attribute/values",
            {
                "description_category_id": int(category["description_category_id"]),
                "type_id": int(category["type_id"]),
                "attribute_id": int(attribute_id),
                "last_value_id": 0,
                "limit": 1000,
                "language": "RU",
            },
        )
        values = response.get("result", [])
        if isinstance(values, dict):
            values = values.get("values", [])
        dictionaries[str(attribute_id)] = values if isinstance(values, list) else []
    return dictionaries
