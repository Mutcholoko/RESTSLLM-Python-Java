#!/usr/bin/env python3
"""
Ferramenta complementar: converte testes Java baseados em REST Assured
para chamadas diretas aos controllers/models, reutilizando o llm-processor.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

PROMPT_TEMPLATE = """Você é um engenheiro de software especializado em testes de integração e refatoração de código.
Converta testes Java que usam REST Assured para testes diretos de backend.
Use os controllers e models abaixo como fonte da verdade.
Responda apenas com o arquivo Java final.

### Controllers
{controllers}

### Models
{models}

### Tests REST Assured
{tests}
"""


def read_snippets(files: list[Path], max_chars: int = 20000) -> str:
    chunks = []
    remaining = max_chars
    for file in files:
        if remaining <= 0:
            break
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = file.read_text(encoding="latin-1")
        snippet = text[:remaining]
        remaining -= len(snippet)
        chunks.append(f"// File: {file}\n{snippet}")
    return "\n\n".join(chunks)


def build_prompt(controllers: list[Path], models: list[Path], tests: Path) -> str:
    controllers_text = read_snippets(controllers, max_chars=15000) or "// controllers não encontrados"
    models_text = read_snippets(models, max_chars=15000) or "// models não encontrados"
    tests_text = read_snippets([tests], max_chars=20000)
    return PROMPT_TEMPLATE.format(
        controllers=controllers_text,
        models=models_text,
        tests=tests_text,
    )


def extract_code_from_output(raw: str) -> str:
    """
    Extrai apenas o bloco de código Java dos outputs do llm-processor.
    """

    lines = raw.splitlines()
    buffer: list[str] = []
    capturing = False
    saw_fence = False

    for line in lines:
        striped = line.strip()
        if striped.startswith("```"):
            capturing = not capturing
            saw_fence = True
            continue
        if capturing:
            buffer.append(line)

    if saw_fence and buffer:
        return "\n".join(buffer).strip() + "\n"
    return raw.strip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Converte testes Java REST Assured em testes diretos.")
    parser.add_argument("--repo-dir", required=True, help="Diretório do repositório clonado.")
    parser.add_argument("--test-file", required=True, help="Arquivo de teste (REST Assured) a converter.")
    parser.add_argument("--controllers-glob", default="src/main/java/**/*Controller.java")
    parser.add_argument("--models-glob", default="src/main/java/**/*.java")
    parser.add_argument(
        "--tests-dir",
        default="src/test/java",
        help="Diretório (relativo ao repositório) onde o teste convertido será salvo.",
    )
    parser.add_argument(
        "--output-file",
        help="Nome base para o arquivo convertido (sem caminho). Será salvo dentro de tests-dir com extensão .java.",
    )
    parser.add_argument("--llm-processor-dir", required=True, help="Diretório do llm-processor.")
    parser.add_argument("--llm", default="gpt")
    parser.add_argument(
        "--system-command-file",
        help="Arquivo 0_system_command.txt a ser copiado para o diretório temporário (default: prompt-engineering/prompts-java/0_system_command.txt dentro do repo).",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    repo_dir = Path(args.repo_dir).resolve()
    test_file = Path(args.test_file).resolve()
    tests_dir = (repo_dir / args.tests_dir).resolve()
    tests_dir.mkdir(parents=True, exist_ok=True)

    if args.output_file:
        output_stem = Path(args.output_file).stem
    else:
        output_stem = test_file.stem
    output_file = tests_dir / f"{output_stem}.java"

    controllers = list(repo_dir.glob(args.controllers_glob))
    models = [path for path in repo_dir.glob(args.models_glob) if path.suffix == ".java"]

    default_candidates = [
        repo_dir.parent / "prompt-engineering" / "prompts-java" / "0_system_command.txt",
        repo_dir / "prompt-engineering" / "prompts-java" / "0_system_command.txt",
    ]
    if args.system_command_file:
        system_prompt_path = Path(args.system_command_file).resolve()
    else:
        system_prompt_path = next((candidate for candidate in default_candidates if candidate.exists()), default_candidates[0])
    if not system_prompt_path.exists():
        raise SystemExit(f"Arquivo de system prompt não encontrado: {system_prompt_path}")

    prompt_content = build_prompt(controllers, models, test_file)
    temp_dir = tests_dir / "_conversion_prompts"
    temp_dir.mkdir(parents=True, exist_ok=True)
    output_dir = tests_dir / "_conversion_outputs" / test_file.stem
    prompt_file = temp_dir / f"convert_{test_file.stem}.txt"
    prompt_file.write_text(prompt_content, encoding="utf-8")
    (temp_dir / "0_system_command.txt").write_text(system_prompt_path.read_text(encoding="utf-8"), encoding="utf-8")

    cmd = [
        sys.executable,
        "main.py",
        f"--prompts-dir={str(temp_dir)}",
        f"--output-dir={str(output_dir)}",
        f"--llms={args.llm}",
    ]

    if args.dry_run:
        print(f"[DRY-RUN] {' '.join(cmd)} (cwd={args.llm_processor_dir})")
        print(prompt_content[:500])
        return

    result = subprocess.run(
        cmd,
        cwd=args.llm_processor_dir,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        print(result.stdout)
        print(result.stderr, file=sys.stderr)
        raise SystemExit(result.returncode)

    output_candidates = sorted(output_dir.glob("*.txt"))
    if not output_candidates:
        raise SystemExit("Nenhum output gerado pelo llm-processor.")

    generated_content = output_candidates[-1].read_text(encoding="utf-8")
    extracted = extract_code_from_output(generated_content)
    if not extracted.strip():
        raise SystemExit("O output do llm-processor não continha código Java utilizável.")

    if output_file.suffix != ".java":
        print(f"[WARN] Destino {output_file} não possui extensão .java; prosseguindo mesmo assim.")

    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(extracted, encoding="utf-8")
    print(f"[INFO] Teste convertido salvo em {output_file}")


if __name__ == "__main__":
    main()

