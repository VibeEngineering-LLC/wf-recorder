import argparse
import difflib
import hashlib
import json
import os
import sys


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Применить правки к файлу")
    parser.add_argument("--target", required=True, help="Целевой файл")
    parser.add_argument("--edits", required=True, help="JSON-файл со списком правок")
    parser.add_argument("--expect-sha", required=True, help="Ожидаемый sha256 (hex)")
    parser.add_argument("--dry-run", action="store_true", help="Только diff, без записи")
    args = parser.parse_args()

    # Читаем целевой файл как байты
    try:
        with open(args.target, "rb") as f:
            raw = f.read()
    except OSError as e:
        print(f"не удалось прочитать {args.target}: {e}", file=sys.stderr)
        return 1

    sha_before = hashlib.sha256(raw).hexdigest()
    if sha_before.lower() != args.expect_sha.lower():
        print(
            f"sha не совпал: ожидался {args.expect_sha}, фактически {sha_before}",
            file=sys.stderr,
        )
        return 2

    # Декодируем как UTF-8
    try:
        has_bom = raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        print(f"не удалось декодировать {args.target} как UTF-8: {e}", file=sys.stderr)
        return 1

    # Запоминаем CRLF и нормализуем на LF
    has_crlf = b"\r\n" in raw
    if has_crlf:
        text = text.replace("\r\n", "\n")

    # Читаем и валидируем JSON-правки
    try:
        with open(args.edits, "r", encoding="utf-8") as f:
            edits = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"не удалось прочитать {args.edits}: {e}", file=sys.stderr)
        return 2

    if not isinstance(edits, list):
        print("формат правок: ожидается список пар [old, new]", file=sys.stderr)
        return 2
    for idx, item in enumerate(edits, 1):
        if not isinstance(item, list) or len(item) != 2:
            print(f"правка {idx}: ожидается список из 2 элементов", file=sys.stderr)
            return 2
        if not isinstance(item[0], str) or not isinstance(item[1], str):
            print(f"правка {idx}: оба элемента должны быть строками", file=sys.stderr)
            return 2

    # Применяем правки по порядку
    current = text
    for k, (old, new) in enumerate(edits, 1):
        count = current.count(old)
        if count != 1:
            print(
                f"правка {k}: якорь найден {count} раз (нужно ровно 1): {old[:60]!r}",
                file=sys.stderr,
            )
            return 3
        current = current.replace(old, new, 1)

    # Компилируем, если .py
    if args.target.endswith(".py"):
        try:
            compile(current, args.target, "exec")
        except SyntaxError as e:
            print(f"синтаксическая ошибка: {e}", file=sys.stderr)
            return 4

    # Восстанавливаем CRLF, если было
    result_text = current
    if has_crlf:
        result_text = result_text.replace("\n", "\r\n")

    # Dry-run: печатаем diff и выходим
    if args.dry_run:
        diff_lines = difflib.unified_diff(
            text.splitlines(keepends=True),
            current.splitlines(keepends=True),
            fromfile=args.target,
            tofile=args.target,
        )
        for line in diff_lines:
            sys.stdout.write(line)
        sys.stdout.flush()
        return 0

    # Атомарная запись
    part_path = args.target + ".part"
    data = (b"\xef\xbb\xbf" if has_bom else b"") + result_text.encode("utf-8")
    with open(part_path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(part_path, args.target)

    sha_after = hashlib.sha256(data).hexdigest()
    print(
        f"готово: {args.target} правок {len(edits)}, "
        f"sha_before={sha_before} sha_after={sha_after}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
