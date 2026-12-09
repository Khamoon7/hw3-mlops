"""Экспорт выбранных трасс для отчета.

python -m nimbus.evaluation.export_traces <метка>=<trace_id> [<метка>=<trace_id> ...]

Для каждой трассы из JSONL-копии (runs/traces/*.jsonl) собираются все спаны и строится дерево.
Результат: reports/traces/<метка>.json (спаны и журнал запроса из БД) и reports/traces/<метка>.md (дерево
с ключевыми атрибутами). Секреты в трассы не попадают (вырезаются при записи спанов).
"""
import json
import sys
from pathlib import Path

from nimbus.evaluation.client import AppClient
from nimbus.settings import settings

# Атрибуты, которые показываем в дереве (остальное есть в JSON)
KEY_ATTRS = ("nimbus.status", "nimbus.error_code", "nimbus.config_version", "nimbus.prompt_version",
             "nimbus.history_messages", "nimbus.step", "llm.model_name", "llm.provider", "nimbus.attempt",
             "llm.token_count.prompt", "llm.token_count.completion", "llm.cost.total", "nimbus.queue_ms",
             "nimbus.first_content_ms", "nimbus.finish_reason", "nimbus.discarded_output", "tool.name",
             "nimbus.tool_status", "nimbus.index_version", "nimbus.filters")


def collect(trace_ids: set[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {t: [] for t in trace_ids}
    for path in sorted((settings.project_root / "runs" / "traces").glob("*.jsonl")):
        with path.open(encoding="utf-8") as f:
            for line in f:
                if not any(t in line[:60] for t in trace_ids):
                    continue
                s = json.loads(line)
                if s["trace_id"] in out:
                    out[s["trace_id"]].append(s)
    return out


def tree_lines(spans: list[dict]) -> list[str]:
    children: dict[str | None, list[dict]] = {}
    ids = {s["span_id"] for s in spans}
    for s in sorted(spans, key=lambda x: x["start"]):
        parent = s["parent_id"] if s["parent_id"] in ids else None
        children.setdefault(parent, []).append(s)
    lines: list[str] = []

    def walk(parent: str | None, depth: int) -> None:
        for s in children.get(parent, []):
            attrs = {k: s["attributes"][k] for k in KEY_ATTRS if k in s["attributes"]}
            extra = " ".join(f"{k.split('.')[-1]}={str(v)[:80]}" for k, v in attrs.items())
            lines.append(f"{'  ' * depth}- {s['name']} [{s['duration_ms']} ms, {s['status']}] {extra}".rstrip())
            walk(s["span_id"], depth + 1)

    walk(None, 0)
    return lines


def main() -> None:
    pairs = dict(a.split("=", 1) for a in sys.argv[1:])
    spans = collect(set(pairs.values()))
    out = settings.project_root / "reports" / "traces"
    out.mkdir(parents=True, exist_ok=True)
    c = AppClient()
    for label, tid in pairs.items():
        ss = sorted(spans[tid], key=lambda x: x["start"])
        if not ss:
            print(f"{label}: трасса {tid} не найдена")
            continue
        root = next((s for s in ss if s["name"] == "agent.request"), ss[0])
        rid = root["attributes"].get("nimbus.request_id")
        log = c.request_log(rid) if rid else None
        (out / f"{label}.json").write_text(json.dumps({"label": label, "trace_id": tid, "request_id": rid,
                                                       "spans": ss, "request_log": log},
                                                      ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        md = [f"# Трасса {label}", "", f"trace_id: `{tid}`, request_id: `{rid}`, спанов: {len(ss)}", "",
              f"Вход: {str(root['attributes'].get('input.value', ''))[:300]}", "",
              f"Выход: {str(root['attributes'].get('output.value', ''))[:500]}", "", "## Дерево спанов", ""]
        md += tree_lines(ss)
        (out / f"{label}.md").write_text("\n".join(md) + "\n", encoding="utf-8")
        print(f"{label}: {len(ss)} спанов -> reports/traces/{label}.json, .md")


if __name__ == "__main__":
    main()
