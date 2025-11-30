#!/usr/bin/env python3
"""
analyze_metrics.py
==================

Consolida os resultados de x projetos processados pelo pipeline:
- Varre cada `projects/java-project-*`.
- Lê o XML de cobertura exportado pela IDE (JUnit) e os relatórios PITest.
- Agrega estatísticas em CSV/Markdown para alimentar o relatório final.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET

COVERAGE_FILENAMES = [
    "jacoco.xml",
    "jacocoTestReport.xml",
    "coverage-ide.xml",
    "intellij-coverage.xml",
]

PITEST_FILENAMES = [
    "mutations.xml",
]


def find_first_file(base: Path, candidates: List[str]) -> Optional[Path]:
    for pattern in candidates:
        hits = list(base.glob(f"**/{pattern}"))
        if hits:
            hits.sort()
            return hits[0]
    return None


def parse_jacoco(xml_path: Path) -> Dict[str, float]:
    if not xml_path or not xml_path.exists():
        return {}
    tree = ET.parse(xml_path)
    counters: Dict[str, Tuple[int, int]] = {}
    for counter in tree.findall(".//counter"):
        ctype = counter.attrib.get("type")
        missed = int(counter.attrib.get("missed", 0))
        covered = int(counter.attrib.get("covered", 0))
        counters[ctype] = (missed, covered)

    def coverage_pct(counter_type: str) -> Optional[float]:
        if counter_type not in counters:
            return None
        missed, covered = counters[counter_type]
        total = missed + covered
        if total == 0:
            return None
        return round(covered / total * 100, 2)

    return {
        "line_coverage": coverage_pct("LINE"),
        "branch_coverage": coverage_pct("BRANCH"),
        "instruction_coverage": coverage_pct("INSTRUCTION"),
    }


def parse_pitest(xml_path: Path) -> Dict[str, float]:
    if not xml_path or not xml_path.exists():
        return {}
    tree = ET.parse(xml_path)
    mutations = tree.findall(".//mutation")
    stats = {"KILLED": 0, "SURVIVED": 0, "NO_COVERAGE": 0}
    for mutation in mutations:
        status = mutation.attrib.get("status", "").upper()
        if status in stats:
            stats[status] += 1
    total = sum(stats.values())
    if total == 0:
        score = None
    else:
        score = round(stats["KILLED"] / total * 100, 2)
    return {
        "mutations_total": total,
        "mutations_killed": stats["KILLED"],
        "mutations_survived": stats["SURVIVED"],
        "mutations_no_coverage": stats["NO_COVERAGE"],
        "mutation_score": score,
    }


def count_generated_tests(output_dir: Path) -> int:
    if not output_dir.exists():
        return 0
    return len(list(output_dir.glob("**/*.java")))


def load_metadata(project_dir: Path) -> Dict[str, str]:
    metadata_path = project_dir / "project.json"
    if not metadata_path.exists():
        return {}
    return json.loads(metadata_path.read_text(encoding="utf-8"))


def collect_project_metrics(project_dir: Path) -> Dict[str, Optional[float]]:
    repo_dir = project_dir / "repo"
    output_dir = project_dir / "prompt-engineering" / "output"

    metadata = load_metadata(project_dir)
    jacoco_xml = find_first_file(repo_dir, COVERAGE_FILENAMES) or find_first_file(project_dir, COVERAGE_FILENAMES)
    pitest_xml = find_first_file(repo_dir, PITEST_FILENAMES)

    jacoco = parse_jacoco(jacoco_xml) if jacoco_xml else {}
    pitest = parse_pitest(pitest_xml) if pitest_xml else {}

    generated_tests = count_generated_tests(output_dir)

    return {
        "project_name": project_dir.name,
        "repo_full_name": metadata.get("full_name"),
        "jacoco_report": str(jacoco_xml) if jacoco_xml else "",
        "pitest_report": str(pitest_xml) if pitest_xml else "",
        "line_coverage": jacoco.get("line_coverage"),
        "branch_coverage": jacoco.get("branch_coverage"),
        "instruction_coverage": jacoco.get("instruction_coverage"),
        "mutation_score": pitest.get("mutation_score"),
        "mutations_total": pitest.get("mutations_total"),
        "tests_generated": generated_tests,
    }


def write_csv(rows: List[Dict[str, Optional[float]]], output_csv: Path) -> None:
    if not rows:
        return
    fieldnames = list(rows[0].keys())
    with output_csv.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def write_markdown(rows: List[Dict[str, Optional[float]]], output_md: Path) -> None:
    if not rows:
        return
    headers = [
        "Projeto",
        "Repo",
        "Linha %",
        "Branch %",
        "Mutation %",
        "# Mutations",
        "# Tests",
    ]

    lines = ["# Resumo de Métricas", ""]
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                [
                    row["project_name"],
                    row.get("repo_full_name") or "-",
                    fmt_pct(row.get("line_coverage")),
                    fmt_pct(row.get("branch_coverage")),
                    fmt_pct(row.get("mutation_score")),
                    str(row.get("mutations_total") or 0),
                    str(row.get("tests_generated") or 0),
                ]
            )
            + " |"
        )
    output_md.write_text("\n".join(lines), encoding="utf-8")


def fmt_pct(value: Optional[float]) -> str:
    return f"{value:.2f}%" if value is not None else "-"


def main() -> None:
    parser = argparse.ArgumentParser(description="Agrega métricas de cobertura/mutation dos projetos Java.")
    parser.add_argument("--projects-dir", default="../projects", help="Diretório raiz contendo java-project-*")
    parser.add_argument("--output-csv", default="../cursor_writing/results_summary.csv")
    parser.add_argument("--output-md", default="../cursor_writing/results_summary.md")
    args = parser.parse_args()

    projects_root = Path(args.projects_dir).resolve()
    rows: List[Dict[str, Optional[float]]] = []
    for project_dir in sorted(projects_root.glob("java-project-*")):
        rows.append(collect_project_metrics(project_dir))

    ensure_parent(Path(args.output_csv))
    ensure_parent(Path(args.output_md))
    write_csv(rows, Path(args.output_csv))
    write_markdown(rows, Path(args.output_md))
    print(f"[INFO] Arquivos gerados: {args.output_csv} e {args.output_md}")


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


if __name__ == "__main__":
    main()

