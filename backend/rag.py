"""Lightweight category search over data/ozon_categories.json + LLM selection (no ChromaDB/PyTorch)."""
import json
import os
import re
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / "backend" / ".env")

CATEGORIES_FILE = Path(
    os.getenv("OZON_CATEGORIES_PATH", str(ROOT / "data" / "ozon_categories.json"))
)


class RagUnavailable(RuntimeError):
    def __init__(self, message, code="rag_unavailable"):
        super().__init__(message)
        self.code = code


def _flatten_ozon_tree(nodes, parent_path=None, current_category_id=None):
    """Рекурсивно разворачивает дерево ozon_categories.json в плоский список конечных типов."""
    parent_path = parent_path or []
    items = []

    for node in nodes:
        cat_id = node.get("description_category_id", current_category_id)
        cat_name = node.get("category_name")
        type_id = node.get("type_id")
        type_name = node.get("type_name")
        children = node.get("children") or []

        if type_id and type_name and not children:
            full_path = " > ".join(parent_path + [type_name])
            if cat_id:
                items.append(
                    {
                        "description_category_id": int(cat_id),
                        "type_id": int(type_id),
                        "category_name": full_path,
                        "search_text": f"{type_name} {full_path}".lower(),
                    }
                )
        elif children:
            next_path = parent_path + ([cat_name] if cat_name else [])
            items.extend(_flatten_ozon_tree(children, next_path, cat_id))

    return items


@lru_cache(maxsize=1)
def load_categories():
    if not CATEGORIES_FILE.is_file():
        raise RagUnavailable(
            f"Файл категорий не найден: {CATEGORIES_FILE}",
            "rag_index_missing",
        )
    with open(CATEGORIES_FILE, "r", encoding="utf-8") as f:
        raw = json.load(f)

    nodes = raw.get("result", raw) if isinstance(raw, dict) else raw
    items = _flatten_ozon_tree(nodes)
    if not items:
        raise RagUnavailable(
            "В файле ozon_categories.json не найдено конечных категорий.",
            "rag_index_missing",
        )
    return items


def retrieve_category_candidates(user_query: str, top_k: int = 15):
    try:
        from rapidfuzz import fuzz, process
    except ImportError:
        raise RagUnavailable(
            "Не установлена библиотека rapidfuzz: pip install rapidfuzz",
            "rag_dependencies_missing",
        )

    categories = load_categories()
    query = user_query.strip().lower()
    if not query:
        return []

    choices = [item["search_text"] for item in categories]
    matches = process.extract(
        query,
        choices,
        scorer=fuzz.WRatio,
        limit=top_k,
    )

    candidates = []
    seen = set()
    for _, _, idx in matches:
        item = categories[idx]
        key = (item["description_category_id"], item["type_id"])
        if key in seen:
            continue
        seen.add(key)
        candidates.append(
            {
                "description_category_id": item["description_category_id"],
                "type_id": item["type_id"],
                "category_name": item["category_name"],
            }
        )
    return candidates


def select_category_with_llm(user_query, candidates, api_key, product_facts=None):
    from openai import OpenAI

    client = OpenAI(
        api_key=api_key,
        base_url="https://api.vsegpt.ru/v1",
        timeout=60,
        max_retries=0,
    )
    response = client.chat.completions.create(
        model=os.getenv("VSEGPT_MODEL", "deepseek/deepseek-v4.1-flash-alt-thinking"),
        messages=[
            {
                "role": "system",
                "content": (
                    "Выбери одну наиболее подходящую категорию Ozon только из списка кандидатов. "
                    "Верни строго JSON с ключами description_category_id и type_id, без markdown и пояснений."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Ключевой запрос: {user_query}\n"
                    f"Дополнительные факты с фотографий: {json.dumps(product_facts or {}, ensure_ascii=False)}\n"
                    f"Кандидаты: {json.dumps(candidates, ensure_ascii=False)}"
                ),
            },
        ],
        temperature=0.0,
    )
    raw = (response.choices[0].message.content or "").strip()
    result = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", raw).strip())
    if not isinstance(result, dict):
        raise ValueError("Неверный формат категории")

    for candidate in candidates:
        if (candidate["description_category_id"], candidate["type_id"]) == (
            result.get("description_category_id"),
            result.get("type_id"),
        ):
            return candidate
    raise ValueError("Категория отсутствует среди кандидатов")


def find_ozon_category(user_query: str, top_k: int = 15, product_facts=None):
    try:
        facts = product_facts or {}
        retrieval_terms = [user_query]
        for key in ("product_name", "product_type", "brand", "color", "material", "rag_keyword"):
            value = facts.get(key)
            if isinstance(value, str) and value.strip():
                retrieval_terms.append(value.strip())
        for key in ("visual_features", "visible_text"):
            value = facts.get(key)
            if isinstance(value, list):
                retrieval_terms.extend(str(item) for item in value[:8] if item)
        enriched_query = " ".join(retrieval_terms)
        candidates = retrieve_category_candidates(enriched_query, top_k)
    except RagUnavailable as error:
        return {"error": str(error), "error_code": error.code}
    except Exception:
        return {
            "error": "Не удалось выполнить поиск по каталогу категорий Ozon.",
            "error_code": "rag_retrieval_failed",
        }

    if not candidates:
        return {
            "error": "Подходящие категории не найдены. Попробуйте уточнить название товара.",
            "error_code": "rag_no_candidates",
        }

    selected = candidates[0]
    source = "fuzzy"
    notice = "Категория подобрана по каталогу Ozon. Проверьте её перед продолжением."

    api_key = os.getenv("VSEGPT_API_KEY")
    if api_key:
        try:
            selected = select_category_with_llm(user_query, candidates, api_key, product_facts)
            source = "fuzzy_llm"
            notice = ""
        except Exception:
            notice = "Уточнение категории через ИИ недоступно. Показан лучший вариант из каталога."

    return {**selected, "source": source, "notice": notice, "candidates": candidates}


# if __name__ == "__main__":
#     print(json.dumps(find_ozon_category("ботинки для похода"), ensure_ascii=False, indent=2))