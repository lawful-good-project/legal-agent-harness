#!/usr/bin/env python
"""CLI калибровочного harness (stdlib-only).

Команды:
  validate-cases  проверить JSONL с кейсами
  export-cases    экспортировать все поправки графа в JSONL-кейсы
  run             прогнать кейсы через адаптер
  replay          прогнать кейсы через заготовленные ответы
  report          вывести отчёт по прогону
  compare-runs    сравнить совпадения двух прогонов по case_id
  validate-graph  проверить уникальность узлов и ссылки графа
  import-calibrations  импортировать размеченные калибровки в кейсы
  audit-calibrations   проверить структуру и дубликаты калибровок
  extract-documents    обработать локальные акты из файлов и каталогов

Коды возврата:
  0 — успех; 1 — ошибка; 2 — ошибка аргументов (argparse).
  3 — обнаружена регрессия при сравнении с --fail-on-regression.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Разрешаем запуск без установки пакета (src-layout).
_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

# Русский вывод в CLI: не падать на консолях с cp1251.
for _stream in (sys.stdout, sys.stderr):
    reconfigure = getattr(_stream, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass

from legal_agent_harness import (  # noqa: E402
    CaseValidationError,
    DocumentError,
    HarnessError,
    Redactor,
    analyze_sessions,
    audit_records,
    build_cases,
    cases_from_records,
    discover_documents,
    load_calibration_records,
    load_cases,
    load_document,
    load_responses,
    render_audit_report,
    render_date_review,
    render_insights,
    run_case,
    validate_case,
    validate_graph,
)
from legal_agent_harness.adapters import (  # noqa: E402
    AdapterError,
    get_adapter,
)
from legal_agent_harness.core import (  # noqa: E402
    _DuplicateKeyError,
    _reject_duplicate_keys,
)
from legal_agent_harness.validation_app import extract_graph  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REGRESSION = 3

EPILOG = (
    "Примеры:\n"
    "  python scripts/run_harness.py validate-cases examples/cases.jsonl\n"
    "  python scripts/run_harness.py replay --cases examples/cases.jsonl "
    "--responses examples/responses.jsonl\n"
    "  python scripts/run_harness.py run --cases examples/cases.jsonl "
    '--command "python agent.py" --timeout 10 --max-output-bytes 200000\n'
    "  python scripts/run_harness.py import-calibrations records.jsonl "
    "--out examples/calibration_cases.jsonl\n"
    "  python scripts/run_harness.py extract-documents --paths corpus "
    "--out out/corpus --cases out/corpus_cases.jsonl\n"
)


def cmd_validate_cases(args: argparse.Namespace) -> int:
    """Проверяет JSONL с кейсами и печатает число валидных кейсов."""
    try:
        cases = load_cases(args.cases)
    except (CaseValidationError, HarnessError) as exc:
        print(f"ОШИБКА валидации кейсов: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"OK: {len(cases)} кейсов прошли валидацию")
    return EXIT_OK


def _select_cases(cases, case_ids):
    """Выбирает кейсы в порядке файла; опечатка в ID останавливает запуск."""
    if case_ids is None:
        return cases
    selected = set(case_ids)
    unknown = sorted(selected - {case["case_id"] for case in cases})
    if unknown:
        raise HarnessError(
            f"неизвестные case_id: {unknown}; проверьте --case-id и файл кейсов"
        )
    return [case for case in cases if case["case_id"] in selected]


def _run_all(cases, adapter, args) -> int:
    results = []
    for case in cases:
        result = run_case(
            case,
            adapter,
            max_rounds=args.max_rounds,
            redactor=Redactor(),
        )
        results.append(result)
    payload = [r.to_dict() for r in results]
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    approved = sum(1 for r in results if r.approved)
    print(
        f"\nИтого: {approved}/{len(results)} одобрено, "
        f"все требуют экспертного одобрения.",
        file=sys.stderr,
    )
    return EXIT_OK


def cmd_replay(args: argparse.Namespace) -> int:
    """Прогоняет кейсы через заготовленные JSON-ответы."""
    try:
        cases = _select_cases(load_cases(args.cases), args.case_ids)
        responses = load_responses(args.responses)
        adapter = get_adapter("replay", responses=responses)
    except (CaseValidationError, HarnessError) as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return EXIT_ERROR
    return _run_all(cases, adapter, args)


def cmd_run(args: argparse.Namespace) -> int:
    """Прогоняет кейсы через локальный процесс (без сети)."""
    try:
        cases = _select_cases(load_cases(args.cases), args.case_ids)
        adapter = get_adapter(
            "local-process",
            command=args.command,
            timeout=args.timeout,
            max_output_bytes=args.max_output_bytes,
            use_shell=False,
        )
    except (CaseValidationError, HarnessError, AdapterError) as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return EXIT_ERROR
    return _run_all(cases, adapter, args)


def cmd_validate_graph(args: argparse.Namespace) -> int:
    """Проверяет ID и ссылки JSON-графа без изменения входного файла."""
    try:
        with open(args.graph, encoding="utf-8-sig") as fh:
            graph = json.load(fh, object_pairs_hook=_reject_duplicate_keys)
        validate_graph(graph)
    except (
        HarnessError,
        OSError,
        json.JSONDecodeError,
        _DuplicateKeyError,
        UnicodeError,
    ) as exc:
        reason = Redactor().scrub(str(exc))
        print(f"ОШИБКА проверки графа: {reason}", file=sys.stderr)
        return EXIT_ERROR
    print(
        f"OK: ID узлов и ссылки проверены (узлов: {len(graph['nodes'])}, "
        f"связей: {len(graph['edges'])}). Требуется проверка экспертом."
    )
    return EXIT_OK


def cmd_report(args: argparse.Namespace) -> int:
    """Печатает сводный отчёт по JSON-файлу прогона."""
    try:
        with open(args.input, "r", encoding="utf-8") as fh:
            results = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ОШИБКА чтения отчёта: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if not isinstance(results, list):
        print("ОШИБКА: отчёт должен быть JSON-массивом", file=sys.stderr)
        return EXIT_ERROR
    if not all(isinstance(r, dict) for r in results):
        print("ОШИБКА: элементы отчёта должны быть JSON-объектами", file=sys.stderr)
        return EXIT_ERROR
    if not all(
        isinstance(r.get("rounds", 0), int) and not isinstance(r.get("rounds", 0), bool)
        for r in results
    ):
        print("ОШИБКА: поле rounds в отчёте должно быть целым числом", file=sys.stderr)
        return EXIT_ERROR

    total = len(results)
    approved = sum(1 for r in results if r.get("approved"))
    pending = sum(1 for r in results if r.get("needs_expert_approval"))
    print("Отчёт о калибровке")
    print(f"  кейсов:              {total}")
    print(f"  совпало:             {approved}")
    print(f"  ждут эксперта:       {pending}")
    print(
        f"  среднее число раундов: "
        f"{(sum(r.get('rounds', 0) for r in results) / total):.2f}"
        if total
        else "  среднее число раундов: 0.00"
    )
    for r in results:
        mark = "OK " if r.get("approved") else "!! "
        print(
            f"  {mark}{r.get('case_id')} status={r.get('status')} "
            f"rounds={r.get('rounds')}"
        )
        if not r.get("approved"):
            _print_comparison_feedback(r.get("events"))
    return EXIT_OK


def _load_approvals(path: str, label: str) -> dict[str, bool]:
    """Читает только поля, нужные для сравнения двух отчётов."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            rows = json.load(fh, object_pairs_hook=_reject_duplicate_keys)
    except _DuplicateKeyError as exc:
        raise HarnessError(f"{label}: повторяющийся ключ в JSON") from exc
    except OSError as exc:
        raise HarnessError(f"{label}: не удалось открыть или прочитать файл") from exc
    except ValueError as exc:
        raise HarnessError(f"{label}: ожидался JSON в UTF-8") from exc
    if not isinstance(rows, list):
        raise HarnessError(f"{label}: ожидался JSON-массив")

    approvals = {}
    for index, row in enumerate(rows):
        where = f"{label}, запись {index + 1}"
        if not isinstance(row, dict):
            raise HarnessError(f"{where}: ожидался JSON-объект")
        key = row.get("case_id")
        if not isinstance(key, str) or not key.strip():
            raise HarnessError(f"{where}: нужен непустой строковый case_id")
        if key in approvals:
            raise HarnessError(f"{where}: повторяющийся case_id")
        if not isinstance(row.get("approved"), bool):
            raise HarnessError(f"{where}: approved должен быть true или false")
        approvals[key] = row["approved"]
    return approvals


def cmd_compare_runs(args: argparse.Namespace) -> int:
    """Сравнивает автоматические совпадения на общей части двух прогонов."""
    before = _load_approvals(args.before, "Первый прогон")
    after = _load_approvals(args.after, "Второй прогон")
    common = before.keys() & after.keys()
    if not common:
        raise HarnessError("в отчётах нет общих case_id")

    regressions = {key for key in common if before[key] and not after[key]}
    improvements = {key for key in common if not before[key] and after[key]}
    total = len(common)
    print(
        f"Совпадения на общих кейсах: {sum(before[k] for k in common)}/{total}"
        f" → {sum(after[k] for k in common)}/{total}"
    )
    redactor = Redactor()
    for title, keys in (
        ("Регрессии", regressions),
        ("Улучшения", improvements),
        ("Добавлены", after.keys() - before.keys()),
        ("Отсутствуют во втором прогоне", before.keys() - after.keys()),
    ):
        print(f"{title} ({len(keys)})")
        for key in sorted(keys):
            safe_id = redactor.scrub(key)
            print("  " + (safe_id if safe_id.isprintable() else repr(safe_id)))
    if args.fail_on_regression and regressions:
        return EXIT_REGRESSION
    return EXIT_OK


def cmd_export_cases(args: argparse.Namespace) -> int:
    """Экспортирует все поправки графа после валидации и редакции секретов."""
    redactor = Redactor()
    try:
        with open(args.graph, encoding="utf-8-sig") as fh:
            graph = json.load(fh, object_pairs_hook=_reject_duplicate_keys)
        cases = redactor.scrub(build_cases(graph))
        text = "".join(json.dumps(case, ensure_ascii=False) + "\n" for case in cases)
        # Ошибка кодировки не должна очищать уже существующий файл --out.
        text.encode("utf-8")
    except (HarnessError, json.JSONDecodeError, _DuplicateKeyError, UnicodeError) as exc:
        print(f"ОШИБКА экспорта кейсов: {redactor.scrub(str(exc))}", file=sys.stderr)
        return EXIT_ERROR
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
    print(text, end="")
    print(
        f"Экспортировано кейсов: {len(cases)}. Требуется проверка экспертом.",
        file=sys.stderr,
    )
    return EXIT_OK


def _session_paths(raw: str):
    """Возвращает файлы session.jsonl для файла или каталога с сессиями."""
    path = Path(raw)
    if path.is_file():
        return [str(path)]
    if path.is_dir():
        return sorted(str(item) for item in path.rglob("session.jsonl"))
    raise HarnessError(f"путь к сессиям не найден: {raw}")


def cmd_import_calibrations(args: argparse.Namespace) -> int:
    """Импортирует размеченные записи датасета в кейсы harness."""
    try:
        records = load_calibration_records(args.records)
        cases = cases_from_records(records)
        text = "".join(
            json.dumps(case, ensure_ascii=False) + "\n" for case in cases
        )
        text.encode("utf-8")
    except (HarnessError, ValueError, UnicodeError, OSError) as exc:
        print(f"ОШИБКА импорта калибровок: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.out:
        try:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError as exc:
            print(f"ОШИБКА записи кейсов: {exc}", file=sys.stderr)
            return EXIT_ERROR
    print(text, end="")
    print(
        f"Импортировано кейсов: {len(cases)}. Требуется проверка экспертом.",
        file=sys.stderr,
    )

    if args.insights:
        try:
            sessions = (
                analyze_sessions(_session_paths(args.sessions))
                if args.sessions
                else None
            )
            markdown = render_insights(records, sessions, args.snapshot_date)
            Path(args.insights).parent.mkdir(parents=True, exist_ok=True)
            Path(args.insights).write_text(markdown, encoding="utf-8")
        except (HarnessError, ValueError, OSError) as exc:
            print(f"ОШИБКА записи сводки: {exc}", file=sys.stderr)
            return EXIT_ERROR
        print(f"Сводка записана: {args.insights}", file=sys.stderr)
    return EXIT_OK


def cmd_audit_calibrations(args: argparse.Namespace) -> int:
    """Проверяет структурные инварианты выгрузки калибровок."""
    try:
        records = load_calibration_records(args.records)
        report = audit_records(records)
        text = json.dumps(report, ensure_ascii=False, indent=2)
        markdown = render_audit_report(report, Path(args.records).name)
        if args.date_review:
            output = Path(args.date_review)
            source = Path(args.records)
            if output.resolve() == source.resolve() or (output.exists() and output.samefile(source)):
                return EXIT_ERROR
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(render_date_review(records), encoding="utf-8")
    except (HarnessError, ValueError, UnicodeError, OSError) as exc:
        print(f"ОШИБКА аудита калибровок: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(text + "\n", encoding="utf-8")
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(markdown, encoding="utf-8")
    print(text)
    print(
        f"Аудит: записей {report['records']}, ошибок "
        f"{report['error_count']}, предупреждений {report['warning_count']}.",
        file=sys.stderr,
    )
    return EXIT_ERROR if report["error_count"] else EXIT_OK


def cmd_extract_documents(args: argparse.Namespace) -> int:
    """Извлекает поправки из локальных файлов, каталогов и субдиректорий."""
    try:
        references = discover_documents(
            args.paths, recursive=not args.no_recursive
        )
    except DocumentError as exc:
        print(f"ОШИБКА поиска документов: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if not references:
        print(
            f"ОШИБКА: в указанных путях нет документов поддерживаемых форматов",
            file=sys.stderr,
        )
        return EXIT_ERROR

    redactor = Redactor()
    output = Path(args.out) if args.out else None
    if output is not None:
        (output / "graphs").mkdir(parents=True, exist_ok=True)
    summaries = []
    cases = []
    failures = 0
    for index, reference in enumerate(references, start=1):
        try:
            document = load_document(reference)
            identifier = document.relative_path.as_posix()
            graph = extract_graph(
                identifier,
                document.data,
                args.authority,
                args.jurisdiction,
            )
        except (DocumentError, ValueError, OSError) as exc:
            failures += 1
            print(
                f"ПРОПУСК {reference.relative_path.as_posix()}: {exc}",
                file=sys.stderr,
            )
            continue
        graph_path = None
        if output is not None:
            graph_path = output / "graphs" / f"{index:03d}-{document.sha256[:12]}.json"
            graph_path.write_text(
                json.dumps(graph, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        cases.extend(build_cases(graph))
        summaries.append(
            {
                "path": identifier,
                "sha256": document.sha256,
                "records": len(graph["records"]),
                "edges": len(graph["edges"]),
                "graph": (
                    graph_path.relative_to(output).as_posix()
                    if graph_path is not None
                    else None
                ),
            }
        )

    if args.cases:
        text = "".join(
            json.dumps(case, ensure_ascii=False) + "\n"
            for case in redactor.scrub(cases)
        )
        try:
            Path(args.cases).parent.mkdir(parents=True, exist_ok=True)
            Path(args.cases).write_text(text, encoding="utf-8")
        except OSError as exc:
            print(f"ОШИБКА записи кейсов: {exc}", file=sys.stderr)
            return EXIT_ERROR

    print(json.dumps(summaries, ensure_ascii=False, indent=2))
    print(
        f"Обработано документов: {len(summaries)}; пропущено: {failures}; "
        f"черновых кейсов: {len(cases)}. Требуется проверка экспертом.",
        file=sys.stderr,
    )
    return EXIT_OK if summaries else EXIT_ERROR


def _print_comparison_feedback(events: object) -> None:
    """Печатает результаты сравнения полей за последний раунд."""
    if not isinstance(events, list):
        return
    payload = next(
        (
            event.get("payload")
            for event in reversed(events)
            if isinstance(event, dict) and event.get("event") == "validator_feedback"
        ),
        None,
    )
    if not isinstance(payload, dict) or "mismatched_fields" not in payload:
        return
    reason = payload.get("reason")
    if isinstance(reason, str) and reason:
        print(f"     {reason}")

    mismatched_values = payload.get("mismatched_values")
    if not isinstance(mismatched_values, dict):
        return
    for field, values in mismatched_values.items():
        if not isinstance(values, dict) or "expected" not in values:
            continue
        expected = json.dumps(values["expected"], ensure_ascii=False)
        actual = (
            json.dumps(values["actual"], ensure_ascii=False)
            if "actual" in values
            else "отсутствует"
        )
        print(f"       {field} — ожидалось {expected}, получено {actual}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_harness.py",
        description="Калибровочный harness для правовых агентов (только stdlib).",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", metavar="КОМАНДА")

    p_validate = sub.add_parser(
        "validate-cases",
        help="проверить JSONL с кейсами",
        description="Проверка кейсов.",
    )
    p_validate.add_argument("cases", help="путь к JSONL с кейсами")
    p_validate.set_defaults(func=cmd_validate_cases)

    p_export = sub.add_parser(
        "export-cases",
        help="экспортировать все поправки графа в JSONL-кейсы",
        description="Экспорт черновых кейсов для проверки экспертом (без сети).",
    )
    p_export.add_argument("graph", help="путь к JSON-графу из extract_graph")
    p_export.add_argument("--out", help="файл JSONL; кейсы также выводятся в stdout")
    p_export.set_defaults(func=cmd_export_cases)

    p_run = sub.add_parser(
        "run",
        help="прогнать кейсы через локальный процесс",
        description="Прогон через локальный процесс (без сети) с таймаутом и лимитом вывода.",
    )
    p_run.add_argument("--cases", required=True, help="путь к JSONL с кейсами")
    p_run.add_argument("--command", required=True, help="локальная команда агента")
    p_run.add_argument("--timeout", type=float, default=20.0, help="таймаут в секундах")
    p_run.add_argument(
        "--max-output-bytes",
        type=int,
        default=1_000_000,
        help="лимит размера вывода в байтах",
    )
    p_run.add_argument(
        "--max-rounds", type=int, default=3, help="максимум раундов повтора"
    )
    p_run.add_argument("--out", help="файл для сохранения JSON-результатов")
    p_run.set_defaults(func=cmd_run)

    p_replay = sub.add_parser(
        "replay",
        help="прогнать кейсы через заготовленные ответы",
        description="Прогон через ReplayAdapter по JSONL с ответами.",
    )
    p_replay.add_argument("--cases", required=True, help="путь к JSONL с кейсами")
    p_replay.add_argument("--responses", required=True, help="путь к JSONL с ответами")
    p_replay.add_argument(
        "--max-rounds", type=int, default=3, help="максимум раундов повтора"
    )
    p_replay.add_argument("--out", help="файл для сохранения JSON-результатов")
    p_replay.set_defaults(func=cmd_replay)

    for run_parser in (p_run, p_replay):
        run_parser.add_argument(
            "--case-id",
            dest="case_ids",
            action="append",
            metavar="ID",
            help="прогнать только указанный case_id (можно повторять параметр)",
        )

    p_report = sub.add_parser(
        "report", help="вывести отчёт по прогону", description="Сводный отчёт."
    )
    p_report.add_argument("input", help="JSON-файл с результатами прогона")
    p_report.set_defaults(func=cmd_report)

    p_compare = sub.add_parser(
        "compare-runs",
        help="сравнить два прогона по case_id",
        description="Сравнить автоматические совпадения на общих кейсах двух прогонов.",
    )
    p_compare.add_argument("before", help="JSON-отчёт до изменений")
    p_compare.add_argument("after", help="JSON-отчёт после изменений")
    p_compare.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="вернуть код 3, если хотя бы один общий кейс перестал совпадать",
    )
    p_compare.set_defaults(func=cmd_compare_runs)

    p_graph = sub.add_parser(
        "validate-graph",
        help="проверить уникальность узлов и ссылки графа",
        description="Проверка ID узлов и ссылок edges.from/to (без сети).",
    )
    p_graph.add_argument("graph", help="путь к JSON-графу")
    p_graph.set_defaults(func=cmd_validate_graph)

    p_import = sub.add_parser(
        "import-calibrations",
        help="импортировать размеченные калибровки в кейсы",
        description="Преобразование records.jsonl датасета в кейсы harness (офлайн).",
    )
    p_import.add_argument("records", help="путь к records.jsonl датасета калибровок")
    p_import.add_argument("--out", help="файл JSONL для кейсов")
    p_import.add_argument(
        "--insights", help="файл markdown со сводкой по датасету"
    )
    p_import.add_argument(
        "--sessions",
        help="файл session.jsonl или каталог с сессиями для сводки",
    )
    p_import.add_argument(
        "--snapshot-date",
        help="дата снимка для сводки (по умолчанию сегодня)",
    )
    p_import.set_defaults(func=cmd_import_calibrations)

    p_audit = sub.add_parser(
        "audit-calibrations",
        help="проверить структуру и дубликаты выгрузки калибровок",
        description=(
            "Аудит records.jsonl: norm_id, article, amending_doc, даты, "
            "цитаты и дубликаты."
        ),
    )
    p_audit.add_argument("records", help="путь к records.jsonl")
    p_audit.add_argument("--json", help="файл JSON-отчёта")
    p_audit.add_argument("--report", help="файл markdown-отчёта")
    p_audit.add_argument("--date-review", help="markdown-список дат для проверки экспертом")
    p_audit.set_defaults(func=cmd_audit_calibrations)

    p_documents = sub.add_parser(
        "extract-documents",
        help="обработать локальные акты из файлов и каталогов",
        description=(
            "Обход указанных файлов и каталогов (по умолчанию со всеми "
            "субдиректориями) и черновое извлечение поправок."
        ),
    )
    p_documents.add_argument(
        "--paths",
        nargs="+",
        required=True,
        metavar="ПУТЬ",
        help="файлы и/или каталоги с уже скачанными актами",
    )
    p_documents.add_argument(
        "--out", help="каталог для JSON-графов (graphs/ внутри него)"
    )
    p_documents.add_argument(
        "--cases", help="файл JSONL для черновых кейсов из всех документов"
    )
    p_documents.add_argument(
        "--authority", default="не указан", help="орган для поля source.authority"
    )
    p_documents.add_argument(
        "--jurisdiction", default="OTHER", help="юрисдикция источника"
    )
    p_documents.add_argument(
        "--no-recursive",
        action="store_true",
        help="не обходить субдиректории",
    )
    p_documents.set_defaults(func=cmd_extract_documents)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_ERROR
    try:
        return args.func(args)
    except (HarnessError, AdapterError) as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except OSError as exc:
        # Нет файла кейсов/ответов, нет каталога для --out и т.п.
        print(f"ОШИБКА работы с файлом: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
