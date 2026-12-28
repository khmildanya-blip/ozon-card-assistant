from openai import OpenAI, APIStatusError
from dotenv import load_dotenv
import base64
import json
import re
import os
import mimetypes
import sys

load_dotenv()

YANDEX_API_KEY = os.getenv("YANDEX_API_KEY")
YANDEX_FOLDER_ID = os.getenv("YANDEX_FOLDER_ID")

if not YANDEX_API_KEY or not YANDEX_FOLDER_ID:
    print("Ошибка: не найдены YANDEX_API_KEY или YANDEX_FOLDER_ID в .env")
    raise ValueError("Не найдены YANDEX_API_KEY или YANDEX_FOLDER_ID в .env файле")

client = OpenAI(
    api_key=YANDEX_API_KEY,
    base_url="https://ai.api.cloud.yandex.net/v1",
    project=YANDEX_FOLDER_ID,
)

try:
    from PIL import Image
    import io

    HAS_PIL = True
except ImportError:
    HAS_PIL = False

MAX_IMAGE_SIZE = (1024, 1024)


def image_to_base64(image_path):
    mime_type, _ = mimetypes.guess_type(image_path)
    if not mime_type or not mime_type.startswith("image/"):
        mime_type = "image/jpeg"
    if HAS_PIL:
        with Image.open(image_path) as img:
            img.thumbnail(MAX_IMAGE_SIZE, Image.LANCZOS)
            if img.mode != "RGB":
                img = img.convert("RGB")
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=85)
            b64_data = base64.b64encode(buffer.getvalue()).decode("utf-8")
        return f"data:image/jpeg;base64,{b64_data}"
    with open(image_path, "rb") as image_file:
        b64_data = base64.b64encode(image_file.read()).decode("utf-8")
    return f"data:{mime_type};base64,{b64_data}"


def get_universal_prompt():
    return """Ты — модуль визуального извлечения фактов о товаре для маркетплейса.
Твоя задача — НЕ создавать карточку товара и НЕ придумывать характеристики.
Изучи все переданные фотографии одного товара и верни только факты, которые
можно увидеть на изображениях или прочитать на упаковке.

Верни строго JSON следующей структуры:
{
  "product_name": "краткое нейтральное название товара или null",
  "product_type": "тип товара или null",
  "brand": "бренд, только если читается/виден, иначе null",
  "color": "основной видимый цвет или null",
  "material": "материал только если явно указан или однозначно виден, иначе null",
  "visible_text": ["дословные фрагменты текста с товара/упаковки"],
  "visual_features": ["объективные видимые особенности"],
  "dimensions": null,
  "weight": null,
  "volume": null,
  "model": null,
  "country_of_origin": null,
  "rag_keyword": "2-5 слов для поиска категории Ozon",
  "raw_text": "весь различимый текст с товара и упаковки",
  "uncertain_fields": ["характеристики, которые нельзя достоверно определить по фото"]
}

Правила:
1. Не делай выводов о невидимых свойствах: объеме, размере, весе, составе,
   стране производства, назначении и совместимости, если этого нет на фото.
2. Если значение неизвестно, используй JSON null. Не используй строки "неизвестно",
   "не определено", "0" вместо null.
3. Не угадывай бренд и модель. Текст с упаковки переписывай без исправления.
4. Не генерируй описание, SEO, рекламные фразы и характеристики для карточки.
5. Не добавляй атрибуты, которых нет в схеме.
6. Все текстовые значения — на русском, кроме оригинального написания бренда/модели.
7. Верни только валидный JSON без Markdown и пояснений.
"""


def find_json_object(text):
    """Ищем первый сбалансированный {...} перебором скобок - надёжнее regex."""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return text[start:] + "}"


def normalize_keys(data):
    """Режем пробелы из ключей: 'category ' -> 'category'."""
    if not isinstance(data, dict):
        return data
    out = {}
    for k, v in data.items():
        key = k.strip() if isinstance(k, str) else k
        out[key] = v
    return out


def extract_result(response):
    """Достаём текст из content, при пустом content пробуем reasoning_content."""
    msg = response.choices[0].message
    text = msg.content
    if not text:
        text = getattr(msg, "reasoning_content", None)
        if text:
            print("content пуст, извлекаю JSON из reasoning_content")
    return text


def clean_markdown(text):
    t = text.strip()
    if t.startswith("```json"):
        t = t[7:]
    if t.startswith("```"):
        t = t[3:]
    if t.endswith("```"):
        t = t[:-3]
    return t.strip()


def call_model(content, max_tokens, disable_thinking):
    kwargs = dict(
        model=f"gpt://{YANDEX_FOLDER_ID}/qwen3.6-35b-a3b",
        messages=[{"role": "user", "content": content}],
        temperature=0.1,
        max_tokens=max_tokens,
    )
    if disable_thinking:
        kwargs["extra_body"] = {"thinking": {"type": "disabled"}}
    return client.chat.completions.create(**kwargs)


def analyze_product(image_paths):
    content = [{"type": "text", "text": get_universal_prompt()}]
    for path in image_paths:
        if not os.path.exists(path):
            print(f"Файл не найден, пропускаем: {path}")
            continue
        image_data_url = image_to_base64(path)
        content.append({"type": "image_url", "image_url": {"url": image_data_url}})

    if len(content) == 1:
        raise ValueError("Не удалось добавить ни одного изображения для анализа.")

    attempts = [
        {"disable_thinking": True, "max_tokens": 8000},
        {"disable_thinking": False, "max_tokens": 8000},
        {"disable_thinking": False, "max_tokens": 16000},
    ]

    last_error = None
    for i, cfg in enumerate(attempts, 1):
        try:
            response = call_model(content, cfg["max_tokens"], cfg["disable_thinking"])
        except APIStatusError as e:
            last_error = e
            print(f"Попытка {i}: API отверг параметры ({e.status_code}), пробуем иначе...")
            continue

        finish = response.choices[0].finish_reason
        raw = extract_result(response)

        if raw:
            cleaned = clean_markdown(raw)
            json_str = find_json_object(cleaned)
            if json_str:
                try:
                    data = json.loads(json_str)
                    return normalize_keys(data)
                except json.JSONDecodeError as e:
                    last_error = f"JSON невалиден: {e}"
                    print(f"Попытка {i}: {last_error}")
                    continue
            else:
                last_error = f"JSON не найден в ответе:\n{raw[:300]}"
        elif finish == "length":
            last_error = "Модель израсходовала весь бюджет токенов на размышления (finish_reason=length)"
            print(f"Попытка {i}: {last_error}")
            continue
        else:
            last_error = f"Пустой ответ (finish_reason={finish})"

    raise ValueError(f"Все попытки исчерпаны. Последняя ошибка:\n{last_error}")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        images_to_analyze = sys.argv[1:]
    else:
        images_to_analyze = [os.getenv("IMAGE_PATH", "img.png")]

    existing_images = [p for p in images_to_analyze if os.path.exists(p)]
    if not existing_images:
        print("Ошибка: не найдено ни одного изображения для анализа.")
        sys.exit(1)

    print(f"Анализирую {len(existing_images)} изображений:\n")
    for img in existing_images:
        print(f" - {os.path.basename(img)} ({os.path.getsize(img) // 1024} KB)")
    print()

    try:
        result = analyze_product(existing_images)
        print("Ключевое слово (RAG):", result.get("rag_keyword"))
        print(f"\nЦвет: {result.get('color', 'Не определен')}")
        print("Распознанный текст (raw_text):")
        print(result.get("raw_text", "Текст не найден"))
    except Exception as e:
        print(f"\nОшибка: {e}")
