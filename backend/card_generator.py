"""DeepSeek-based Ozon card generation with strict attribute allow-list validation."""
import json
import os
import re
from typing import Any



def _client():
    try:
        from openai import OpenAI
    except ImportError as error:
        raise RuntimeError("Не установлен пакет openai: pip install -U openai") from error
    api_key = os.getenv("VSEGPT_API_KEY")
    if not api_key:
        raise RuntimeError("Не задан VSEGPT_API_KEY")
    return OpenAI(
        api_key=api_key,
        base_url=os.getenv("VSEGPT_BASE_URL", "https://api.vsegpt.ru/v1"),
        timeout=120,
        max_retries=1,
    )


def _extract_json(raw: str) -> dict:
    raw = (raw or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I).strip()
    start = raw.find("{")
    if start < 0:
        raise ValueError("DeepSeek не вернул JSON")
    depth = 0
    in_string = escaped = False
    for i in range(start, len(raw)):
        ch = raw[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                result = json.loads(raw[start:i + 1])
                if not isinstance(result, dict):
                    break
                return result
    raise ValueError("Не удалось разобрать JSON DeepSeek")


def _normal(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _dictionary_options(attribute: dict, dictionary_values: dict) -> list:
    attr_id = attribute.get("id", attribute.get("attribute_id"))
    options = dictionary_values.get(str(attr_id), [])
    if isinstance(options, dict):
        options = options.get("result", options.get("values", []))
    return options if isinstance(options, list) else []


def _validate_and_normalize(model_result: dict, ozon_attributes: list, dictionary_values: dict) -> dict:
    allowed = {}
    for attr in ozon_attributes:
        attr_id = attr.get("id", attr.get("attribute_id"))
        if attr_id is not None:
            allowed[int(attr_id)] = attr

    generated = model_result.get("attributes", [])
    if not isinstance(generated, list):
        generated = []

    normalized = []
    seen = set()
    for item in generated:
        if not isinstance(item, dict):
            continue
        try:
            attr_id = int(item.get("attribute_id"))
        except (TypeError, ValueError):
            continue
        if attr_id not in allowed or attr_id in seen:
            continue
        seen.add(attr_id)
        attr = allowed[attr_id]
        value = item.get("value")
        options = _dictionary_options(attr, dictionary_values)

        output = {
            "attribute_id": attr_id,
            "name": attr.get("name"),
            "value": None,
            "dictionary_value_id": None,
            "confidence": item.get("confidence") if isinstance(item.get("confidence"), (int, float)) else None,
            "source": item.get("source") if item.get("source") in {"image", "inference", "user", "unknown"} else "unknown",
        }
        if options:
            requested_id = item.get("dictionary_value_id")
            match = None
            if requested_id is not None:
                match = next((o for o in options if str(o.get("id", o.get("dictionary_value_id"))) == str(requested_id)), None)
            if match is None and value is not None:
                match = next((o for o in options if _normal(o.get("value", o.get("name"))) == _normal(value)), None)
            if match:
                output["value"] = match.get("value", match.get("name"))
                output["dictionary_value_id"] = match.get("id", match.get("dictionary_value_id"))
        elif value is not None:
            output["value"] = value
        normalized.append(output)

    # Return every Ozon field, including unfilled ones, so frontend can highlight gaps.
    existing = {x["attribute_id"] for x in normalized}
    for attr_id, attr in allowed.items():
        if attr_id not in existing:
            normalized.append({
                "attribute_id": attr_id,
                "name": attr.get("name"),
                "value": None,
                "dictionary_value_id": None,
                "confidence": 0,
                "source": "unknown",
            })

    normalized.sort(key=lambda x: x["attribute_id"])
    return {
        "product_name": model_result.get("product_name"),
        "description": model_result.get("description"),
        "seo_title": model_result.get("seo_title"),
        "seo_keywords": model_result.get("seo_keywords") if isinstance(model_result.get("seo_keywords"), list) else [],
        "attributes": normalized,
        "generation_warnings": model_result.get("warnings") if isinstance(model_result.get("warnings"), list) else [],
    }


def generate_card(recognition: dict, category: dict, ozon_attributes: list, dictionary_values: dict) -> dict:
    """Generate complete listing text and values; dictionary attributes are allow-listed."""
    model = os.getenv("VSEGPT_MODEL", "deepseek/deepseek-v4.1-flash-alt-thinking")
    system_prompt = """Ты — эксперт по созданию карточек товаров для Ozon.
Заполни карточку на основе распознанных данных и своих знаний о товаре.

ПРАВИЛА ЗАПОЛНЕНИЯ:
1. Используй распознанные данные (title, author, isbn и т.д.) как ОСНОВУ.
2. Для атрибутов, которые НЕ распознаны по фото, но ЛОГИЧЕСКИ СЛЕДУЮТ из данных — 
   заполняй их на основе своих знаний.
   
   ПРИМЕРЫ:
   - Распознано: title="Мастер и Маргарита", author="Булгаков"
   - Атрибут "Жанр" → заполни "Художественная литература, Мистическая проза"
   - Атрибут "Возрастное ограничение" → заполни "16+"
   - Атрибут "Страна производства" → заполни "Россия"
   
3. Для словарных атрибутов выбирай ТОЛЬКО из переданного списка dictionary_values.
   Если подходящего варианта нет — оставь null.
4. Не заполняй поля, которые НЕЛЬЗЯ логически вывести из распознанных данных 
   (например, точный вес, если его нет на фото).
5. Название, описание и SEO должны быть информативными.
6. Верни только JSON указанной структуры.

Формат:
{
  "product_name": "...",
  "description": "...",
  "seo_title": "...",
  "seo_keywords": ["..."],
  "attributes": [
    {"attribute_id": 123, "value": "... или null",
     "dictionary_value_id": 456 или null, "confidence": 0.95,
     "source": "image|inference|unknown"}
  ],
  "warnings": ["..."]
}

source:
- "image" — данные распознаны по фото
- "inference" — данные выведены логически из распознанных
- "unknown" — не удалось определить
"""
    payload = {
        "recognized_product_facts": recognition,
        "selected_ozon_category": category,
        "ozon_attribute_schema": ozon_attributes,
        "allowed_dictionary_values_by_attribute_id": dictionary_values,
    }
    response = _client().chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)},
        ],
        temperature=0.1,
    )
    raw = response.choices[0].message.content or getattr(response.choices[0].message, "reasoning_content", "")
    parsed = _extract_json(raw)
    return _validate_and_normalize(parsed, ozon_attributes, dictionary_values)
