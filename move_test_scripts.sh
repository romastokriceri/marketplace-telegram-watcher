#!/usr/bin/env bash
#
# Переносить тестові/діагностичні скрипти в окрему папку і додає її в
# .gitignore. За замовчуванням — DRY-RUN: тільки показує, що було б
# перенесено, нічого не чіпає. Запусти з --apply, коли переконаєшся, що
# список правильний.
#
# Використання (з кореня твого репозиторію):
#   ./move_test_scripts.sh              # dry-run, нічого не міняє
#   ./move_test_scripts.sh --apply      # реально переносить + править .gitignore
#
# Якщо це git-репозиторій — переносить через `git mv` (зберігає історію
# файлу), інакше через звичайний `mv`.

set -euo pipefail

# ---- НАЛАШТУВАННЯ: підправ під себе перед запуском ----

# Куди переносити.
TARGET_DIR="scripts/diagnostics"

# Патерни файлів, які вважаються тестовими/діагностичними.
# Додай/прибери свої — це не вичерпний список, а стартова здогадка на
# основі назв, які вже траплялись у нашому листуванні
# (diagnose_ka_price_description.py, get_ka.py тощо).
PATTERNS=(
    "diagnose_*.py"
    "debug_*.py"
    "check_*.py"
    "test_*.py"
    "*_test.py"
    "*_diag*.py"
    "dump_context.py"
    "get_ka.py"
)

# ---- логіка нижче зазвичай можна не чіпати ----

APPLY=0
if [[ "${1:-}" == "--apply" ]]; then
    APPLY=1
fi

IS_GIT_REPO=0
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    IS_GIT_REPO=1
fi

# Збираємо унікальний список файлів, що збіглись хоч з одним патерном
# (і лежать у корені, куди запущено скрипт — не рекурсивно, щоб
# випадково не захопити щось із node_modules/venv тощо).
matched_files=()
for pattern in "${PATTERNS[@]}"; do
    for f in $pattern; do
        [[ -f "$f" ]] || continue
        # уникаємо дублів, якщо файл збігся з кількома патернами
        already_listed=0
        for existing in "${matched_files[@]:-}"; do
            [[ "$existing" == "$f" ]] && already_listed=1 && break
        done
        [[ $already_listed -eq 0 ]] && matched_files+=("$f")
    done
done

if [[ ${#matched_files[@]} -eq 0 ]]; then
    echo "Нічого не знайдено за поточними патернами. Перевір PATTERNS у скрипті."
    exit 0
fi

echo "Знайдено файлів: ${#matched_files[@]}"
for f in "${matched_files[@]}"; do
    echo "  - $f"
done

if [[ $APPLY -eq 0 ]]; then
    echo
    echo "Це DRY-RUN — нічого не перенесено."
    echo "Якщо список правильний, запусти: $0 --apply"
    exit 0
fi

mkdir -p "$TARGET_DIR"

echo
echo "Переношу в '$TARGET_DIR'..."
for f in "${matched_files[@]}"; do
    # git mv падає, якщо файл ще не закомічений ("not under version
    # control") — а це типова ситуація саме для чорнових діагностичних
    # скриптів. Використовуємо git mv лише для вже трекнутих файлів,
    # інакше звичайний mv.
    if [[ $IS_GIT_REPO -eq 1 ]] && git ls-files --error-unmatch -- "$f" >/dev/null 2>&1; then
        git mv -- "$f" "$TARGET_DIR/"
    else
        mv -- "$f" "$TARGET_DIR/"
    fi
    echo "  перенесено: $f -> $TARGET_DIR/$f"
done

# Додаємо TARGET_DIR у .gitignore, якщо ще не додано (ідемпотентно —
# повторний запуск не задублює рядок).
GITIGNORE=".gitignore"
touch "$GITIGNORE"
if ! grep -qxF "$TARGET_DIR/" "$GITIGNORE" 2>/dev/null; then
    echo "$TARGET_DIR/" >> "$GITIGNORE"
    echo "Додано '$TARGET_DIR/' у $GITIGNORE"
else
    echo "'$TARGET_DIR/' вже є в $GITIGNORE, пропускаю"
fi

if [[ $IS_GIT_REPO -eq 1 ]]; then
    echo
    echo "Готово. Перевір 'git status' і закомить зміни:"
    echo "  git add -A && git commit -m 'chore: move diagnostic scripts to $TARGET_DIR'"
else
    echo
    echo "Готово (не git-репозиторій, .gitignore створено/оновлено про всяк випадок)."
fi
