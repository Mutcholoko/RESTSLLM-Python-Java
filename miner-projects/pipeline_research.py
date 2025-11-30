#!/usr/bin/env python3
"""
pipeline_research.py
====================

Orquestrador para o pipeline descrito no plano de pesquisa:

1. Lê o resultado da mineração (CSV) com, no mínimo, 10 projetos Java.
2. Cria a estrutura `projects/java-project-{n}` com subpastas padronizadas.
3. Clona os repositórios, detecta Maven/Gradle e registra o build system.
4. Prepara diretórios de prompt e arquivos-base para o LLM-processor.
5. (Opcional) Executa o `llm-processor` para gerar testes com GPT-4o.
6. (Opcional) Dispara configuração e execução das métricas (cobertura via IDE + PITest).

O script é “semi-automatizado”: cada etapa pode ser desativada via flags.
Ele também funciona em modo `--dry-run`, registrando os comandos sem
executá-los — ideal para ambientes WSL/Arch onde evitamos execuções reais
durante a preparação do estudo.
"""

from __future__ import annotations

import argparse
import builtins
import csv
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

import math
import time

try:
    import yaml  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - optional dependency
    yaml = None

# ---------------------------------------------------------------------------
# Dataclasses e utilidades
# ---------------------------------------------------------------------------


@dataclass
class ProjectRecord:
    """Representa uma linha do CSV de seleção/mineração."""

    domain: str
    full_name: str
    repo_url: str
    license_spdx: str
    stars: int
    lang_top1: str
    openapi_paths: List[str]
    openapi_versions: List[str]
    size_bucket: str

    @property
    def slug(self) -> str:
        owner, name = self.full_name.split("/", 1)
        return f"{owner}-{name}".lower().replace("_", "-")


@dataclass(frozen=True)
class LanguagePromptConfig:
    """Define como preparar prompts e testes para uma linguagem/framework."""

    slug: str
    display_label: str
    short_label: str
    framework_label: str
    namespace_hint: str
    prompt_dir_name: str
    output_dir_name: str
    test_dir_relative: str
    test_extension: str
    prompt_key: str
    output_key: str


@dataclass
class OpenAPIPayload:
    """Conteúdo e metadados derivados da especificação OpenAPI."""

    combined_text: str
    tags: List[str]
    sources: List[str]


@dataclass
class MetricCommand:
    display: str
    argv: List[str]


class MetricCommandError(RuntimeError):
    """Erro específico para falhas na execução de comandos de métricas."""

    def __init__(self, command_display: str, log_path: Path, return_code: int) -> None:
        message = (
            f"Comando '{command_display}' falhou (código {return_code}). Consulte {log_path}."
        )
        super().__init__(message)
        self.command_display = command_display
        self.log_path = log_path
        self.return_code = return_code


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROMPTS_DIR = REPO_ROOT / "general-files" / "default-prompts"
MAX_OPENAPI_PROMPT_CHARS = 60000
SETUP_METRICS_SCRIPT = Path(__file__).resolve().parent / "setup_java_metrics.py"
MAX_PROMPT_TOKENS = 30000
MIN_PROMPT_TOKEN_BUDGET = 2000
TOKEN_LIMIT_REDUCTION_RATIO = 0.85
TOKEN_LIMIT_SAFETY_MARGIN = 1000
MAX_TOKEN_LIMIT_ADJUSTMENTS = 3
APPROX_CHARS_PER_TOKEN = 4
TEST_NAME_METADATA_FILE = "generated_tests.json"
TOKEN_LIMIT_REGEX = re.compile(
    r"Limit\s+(?P<limit>\d+)[^0-9]+Requested\s+(?P<requested>\d+)", re.IGNORECASE | re.DOTALL
)

LANGUAGE_CONFIGS: List[LanguagePromptConfig] = [
    LanguagePromptConfig(
        slug="java",
        display_label="Java (REST-assured)",
        short_label="Java",
        framework_label="REST-assured",
        namespace_hint="com.example.integrationtests",
        prompt_dir_name="prompts-java",
        output_dir_name="output-java",
        test_dir_relative="src/test/java",
        test_extension=".java",
        prompt_key="prompts_java",
        output_key="output_java",
    ),
    LanguagePromptConfig(
        slug="python",
        display_label="Python (PyTest)",
        short_label="Python",
        framework_label="PyTest",
        namespace_hint="tests.integration",
        prompt_dir_name="prompts-python",
        output_dir_name="output-python",
        test_dir_relative="src/test/python",
        test_extension=".py",
        prompt_key="prompts_python",
        output_key="output_python",
    ),
]
LANGUAGE_CONFIG_MAP = {cfg.slug: cfg for cfg in LANGUAGE_CONFIGS}

PIPELINE_LOGGER: Optional[logging.Logger] = None
ORIGINAL_PRINT = builtins.print


def run_command(
    command: List[str],
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    dry_run: bool = False,
) -> subprocess.CompletedProcess:
    """
    Executa um comando shell e retorna o CompletedProcess.
    Se `dry_run=True`, apenas imprime o comando.
    """

    printable = " ".join(command)
    prefix = "[DRY-RUN]" if dry_run else "[RUN]"
    print(f"{prefix} {printable} (cwd={cwd or os.getcwd()})")

    if dry_run:
        # Retorna um objeto compatível para simplificar chamadas posteriores
        return subprocess.CompletedProcess(command, 0, "", "")

    return subprocess.run(
        command,
        cwd=str(cwd) if cwd else None,
        env=env,
        check=True,
        text=True,
        capture_output=False,
    )


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def configure_pipeline_logger(log_path: Path) -> None:
    """
    Configura um logger global que duplica toda saída para um arquivo .log.
    """

    global PIPELINE_LOGGER

    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("pipeline_research")
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)

    logger.handlers.clear()
    logger.addHandler(file_handler)

    PIPELINE_LOGGER = logger

    def print_with_logging(*args, **kwargs):
        target_logger = PIPELINE_LOGGER
        if target_logger is None:
            return ORIGINAL_PRINT(*args, **kwargs)

        file = kwargs.get("file")
        level = logging.ERROR if file is sys.stderr else logging.INFO
        sep = kwargs.get("sep", " ")
        message = sep.join(str(arg) for arg in args)

        if message.strip():
            target_logger.log(level, message)

        return ORIGINAL_PRINT(*args, **kwargs)

    builtins.print = print_with_logging


# ---------------------------------------------------------------------------
# Leitura do CSV
# ---------------------------------------------------------------------------


def load_projects(csv_path: Path, limit: int) -> List[ProjectRecord]:
    if not csv_path.exists():
        raise FileNotFoundError(f"Arquivo de entrada não encontrado: {csv_path}")

    records: List[ProjectRecord] = []
    with csv_path.open("r", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if row.get("final") and row["final"].strip().lower() != "include":
                continue
            lang = row.get("lang_top1") or ""
            if lang.lower() != "java":
                continue
            paths = [p.strip() for p in (row.get("openapi_paths") or "").split(";") if p.strip()]
            versions = [p.strip() for p in (row.get("openapi_versions") or "").split(";") if p.strip()]
            records.append(
                ProjectRecord(
                    domain=row.get("domain_bucket") or row.get("domain") or "unknown",
                    full_name=row["full_name"] if "full_name" in row else row["repo"],
                    repo_url=row.get("repo_url") or row.get("url") or "",
                    license_spdx=row.get("license_spdx") or "",
                    stars=int(row.get("stars") or 0),
                    lang_top1=lang,
                    openapi_paths=paths,
                    openapi_versions=versions,
                    size_bucket=row.get("size_bucket") or "",
                )
            )
            if len(records) >= limit:
                break

    if not records:
        raise ValueError("Nenhum projeto Java elegível foi encontrado no CSV informado.")

    return records


# ---------------------------------------------------------------------------
# Preparação de diretórios / prompts
# ---------------------------------------------------------------------------


def prepare_project_layout(root: Path, index: int, record: ProjectRecord) -> Dict[str, Path]:
    """
    Cria a estrutura padrão descrita no plano:
    projects/java-project-{n}/(repo|prompt-engineering|metrics|logs).
    """

    base = root / f"java-project-{index:02d}-{record.slug}"
    prompt_root = base / "prompt-engineering"
    paths = {
        "base": base,
        "repo": base / "repo",
        "prompt_root": prompt_root,
        "metrics": base / "metrics",
        "logs": base / "logs",
        "metadata": base / "project.json",
    }
    for cfg in LANGUAGE_CONFIGS:
        paths[cfg.prompt_key] = prompt_root / cfg.prompt_dir_name
        paths[cfg.output_key] = prompt_root / cfg.output_dir_name

    for key, path in paths.items():
        if key == "metadata":
            continue
        ensure_dir(path)

    # Persistir metadados para rastreabilidade
    metadata = {
        "full_name": record.full_name,
        "repo_url": record.repo_url,
        "license": record.license_spdx,
        "stars": record.stars,
        "lang": record.lang_top1,
        "openapi_paths": record.openapi_paths,
        "openapi_versions": record.openapi_versions,
        "size_bucket": record.size_bucket,
        "domain": record.domain,
    }
    with paths["metadata"].open("w", encoding="utf-8") as md:
        json.dump(metadata, md, indent=2, ensure_ascii=False)

    return paths


def resolve_language_configs(selection: str) -> List[LanguagePromptConfig]:
    tokens = [token.strip().lower() for token in selection.split(",")] if selection else []
    tokens = [token for token in tokens if token]
    if not tokens:
        tokens = [LANGUAGE_CONFIGS[0].slug]

    configs: List[LanguagePromptConfig] = []
    for token in tokens:
        cfg = LANGUAGE_CONFIG_MAP.get(token)
        if not cfg:
            raise ValueError(f"Linguagem não suportada: {token}. Opções válidas: {', '.join(LANGUAGE_CONFIG_MAP.keys())}")
        if cfg not in configs:
            configs.append(cfg)
    return configs


def load_openapi_payload(record: ProjectRecord, repo_dir: Path) -> OpenAPIPayload:
    if not record.openapi_paths:
        warning = "[AVISO] Nenhum caminho OpenAPI informado no CSV."
        return OpenAPIPayload(combined_text=warning, tags=["default"], sources=[])

    documents: List[tuple[str, str]] = []
    tags: List[str] = []
    for rel_path in record.openapi_paths:
        rel_path = rel_path.strip()
        if not rel_path:
            continue
        source = repo_dir / rel_path
        if not source.exists():
            print(f"[WARN] OpenAPI não encontrado: {source}")
            continue
        try:
            raw = source.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raw = source.read_text(encoding="latin-1")
        documents.append((rel_path, raw))
        if not tags:
            parsed = parse_openapi_document(raw)
            if parsed:
                tags = extract_tags_from_spec(parsed)

    if not documents:
        warning = "[AVISO] Não foi possível localizar nenhum arquivo OpenAPI no repositório clonado."
        return OpenAPIPayload(combined_text=warning, tags=["default"], sources=[])

    if not tags:
        tags = ["default"]

    combined_text = compose_openapi_blob(documents)
    sources = [rel for rel, _ in documents]
    return OpenAPIPayload(combined_text=combined_text, tags=tags, sources=sources)


def parse_openapi_document(raw: str) -> Optional[Any]:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    if yaml:
        try:
            return yaml.safe_load(raw)
        except Exception:
            return None
    return None


def extract_tags_from_spec(data: Any) -> List[str]:
    if not isinstance(data, dict):
        return []

    def append_unique(acc: List[str], value: Optional[str]) -> None:
        if value and value not in acc:
            acc.append(value)

    tags: List[str] = []
    for entry in data.get("tags", []) or []:
        if isinstance(entry, dict):
            append_unique(tags, entry.get("name"))
        elif isinstance(entry, str):
            append_unique(tags, entry)

    paths = data.get("paths")
    if isinstance(paths, dict):
        for operations in paths.values():
            if not isinstance(operations, dict):
                continue
            for operation in operations.values():
                if not isinstance(operation, dict):
                    continue
                for tag in operation.get("tags", []) or []:
                    if isinstance(tag, str):
                        append_unique(tags, tag)

    return tags


def compose_openapi_blob(documents: List[tuple[str, str]]) -> str:
    remaining = MAX_OPENAPI_PROMPT_CHARS
    parts: List[str] = []
    multi_file = len(documents) > 1

    for rel_path, content in documents:
        if remaining <= 0:
            break

        snippet = content[:remaining]
        if len(content) > remaining:
            snippet += "\n# [Conteúdo truncado para caber no prompt]\n"
        remaining -= len(snippet)

        if multi_file:
            parts.append(f"# Arquivo: {rel_path}\n{snippet}")
        else:
            parts.append(snippet)

    return "\n\n".join(parts)


def estimate_token_usage(text: str) -> int:
    if not text:
        return 0
    return math.ceil(len(text) / APPROX_CHARS_PER_TOKEN)


def trim_text_to_token_budget(
    text: str,
    max_tokens: int = MAX_PROMPT_TOKENS,
) -> tuple[str, bool, int, int]:
    """
    Retorna o texto (possivelmente truncado), se houve truncamento,
    e os tokens original/final estimados.
    """

    original_tokens = estimate_token_usage(text)
    if original_tokens <= max_tokens:
        return text, False, original_tokens, original_tokens

    max_chars = max_tokens * APPROX_CHARS_PER_TOKEN
    smart_trimmed = smart_trim_openapi_block(text, max_chars)
    if smart_trimmed is not None:
        trimmed_tokens = estimate_token_usage(smart_trimmed)
        if trimmed_tokens <= max_tokens:
            return smart_trimmed, True, original_tokens, trimmed_tokens
        text = smart_trimmed

    truncated = text[:max_chars].rstrip()
    notice = "\n\n# [Conteúdo truncado automaticamente para caber no limite de 30k tokens]\n"
    truncated += notice
    final_tokens = estimate_token_usage(truncated)
    return truncated, True, original_tokens, final_tokens


def compute_reduced_token_budget(
    current_budget: int,
    limit_tokens: int,
    requested_tokens: int,
) -> int:
    """
    Calcula um novo limite de tokens mais conservador baseado no erro retornado pelo LLM.
    """

    safe_target = min(limit_tokens, requested_tokens) - TOKEN_LIMIT_SAFETY_MARGIN
    safe_target = max(safe_target, MIN_PROMPT_TOKEN_BUDGET)
    reduced = int(safe_target * TOKEN_LIMIT_REDUCTION_RATIO)
    reduced = min(reduced, current_budget - TOKEN_LIMIT_SAFETY_MARGIN)
    reduced = max(reduced, MIN_PROMPT_TOKEN_BUDGET)
    if reduced >= current_budget:
        reduced = max(current_budget - TOKEN_LIMIT_SAFETY_MARGIN, MIN_PROMPT_TOKEN_BUDGET)
    return reduced


def smart_trim_openapi_block(text: str, max_chars: int) -> Optional[str]:
    """
    Tenta reduzir apenas o bloco OpenAPI (```yaml/```json) para caber no limite.
    Retorna o texto ajustado ou None se não for possível localizar o bloco.
    """

    if len(text) <= max_chars:
        return text

    fences = ("```yaml", "```json")
    for fence in fences:
        fence_idx = text.find(fence)
        if fence_idx == -1:
            continue

        block_start = text.find("\n", fence_idx)
        if block_start == -1:
            block_start = fence_idx + len(fence)
        else:
            block_start += 1

        block_end = text.find("```", block_start)
        if block_end == -1:
            continue

        prefix = text[:block_start]
        suffix = text[block_end:]
        note = "# [Swagger truncado automaticamente para caber no limite]\n"
        available = max_chars - len(prefix) - len(suffix) - len(note)
        if available <= 0:
            trimmed_block = ""
        else:
            block = text[block_start:block_end]
            trimmed_block = block[:available]
            if len(block) > available:
                last_break = trimmed_block.rfind("\n")
                if last_break > 0:
                    trimmed_block = trimmed_block[:last_break]
        new_block = trimmed_block.rstrip()
        if new_block:
            new_block += "\n"
        return prefix + new_block + note + suffix

    return None


def replace_openapi_example_block(text: str, spec: str) -> str:
    """
    Substitui o bloco de exemplo (` ```yaml` ou ` ```json`) pelo conteúdo real da OpenAPI.
    """

    if not spec.strip():
        return text

    normalized = spec.strip("\n")
    fences = ("```yaml", "```json")
    for fence in fences:
        start_idx = text.find(fence)
        if start_idx == -1:
            continue
        content_start = start_idx + len(fence)
        end_idx = text.find("```", content_start)
        if end_idx == -1:
            continue
        insertion = f"\n{normalized}\n"
        return text[:content_start] + insertion + text[end_idx:]
    return text


def write_prompt_packages(
    layout_paths: Dict[str, Path],
    record: ProjectRecord,
    language_configs: Sequence[LanguagePromptConfig],
    *,
    token_budget_overrides: Optional[Mapping[str, int]] = None,
    force_rewrite: bool = False,
    payload: Optional[OpenAPIPayload] = None,
) -> OpenAPIPayload:
    repo_dir = layout_paths["repo"]
    payload_obj = payload or load_openapi_payload(record, repo_dir)
    groups = payload_obj.tags or ["default"]
    if payload_obj.sources:
        print(f"[INFO] OpenAPI carregado de: {', '.join(payload_obj.sources)}")
    else:
        print("[WARN] Nenhuma fonte OpenAPI disponível; prompts terão mensagem de aviso.")
    print(f"[INFO] Tags detectadas para prompts: {', '.join(groups)}")

    overrides = token_budget_overrides or {}

    for cfg in language_configs:
        prompts_dir = layout_paths[cfg.prompt_key]
        created = materialize_language_prompts(
            prompts_dir=prompts_dir,
            language_cfg=cfg,
            payload=payload_obj,
            groups=groups,
            token_budget=overrides.get(cfg.slug),
            force_rewrite=force_rewrite,
        )
        if created:
            print(f"[INFO] Criados {len(created)} prompts para {cfg.display_label} em {prompts_dir}")
        else:
            print(f"[INFO] Prompts para {cfg.display_label} já existiam em {prompts_dir}, nada a fazer.")

    return payload_obj


def materialize_language_prompts(
    prompts_dir: Path,
    language_cfg: LanguagePromptConfig,
    payload: OpenAPIPayload,
    groups: Sequence[str],
    token_budget: Optional[int] = None,
    force_rewrite: bool = False,
) -> List[Path]:
    ensure_dir(prompts_dir)
    if not DEFAULT_PROMPTS_DIR.exists():
        raise FileNotFoundError(f"Diretório de templates não encontrado: {DEFAULT_PROMPTS_DIR}")

    created_files: List[Path] = []
    templates = sorted(DEFAULT_PROMPTS_DIR.iterdir())
    for template_path in templates:
        if not template_path.is_file():
            continue

        destination = prompts_dir / template_path.name
        force_overwrite = template_path.name.startswith("3_")
        if destination.exists() and not (force_overwrite or force_rewrite):
            continue

        raw = template_path.read_text(encoding="utf-8")
        processed = transform_template_content(
            template_name=template_path.name,
            raw=raw,
            language_cfg=language_cfg,
            payload=payload,
            groups=list(groups),
        )
        budget = token_budget or MAX_PROMPT_TOKENS
        processed, truncated, original_tokens, final_tokens = trim_text_to_token_budget(
            processed, max_tokens=budget
        )
        if truncated:
            print(
                f"[WARN] Prompt {template_path.name} excedeu ~{original_tokens} tokens. "
                f"Truncado para ~{final_tokens} tokens para respeitar o limite."
            )
        destination.write_text(processed, encoding="utf-8")
        created_files.append(destination)

    return created_files


def transform_template_content(
    template_name: str,
    raw: str,
    language_cfg: LanguagePromptConfig,
    payload: OpenAPIPayload,
    groups: List[str],
) -> str:
    text = raw
    replacements = [
        ("dotnet (xUnit)", language_cfg.display_label),
        ("dotnet", language_cfg.short_label),
        ("xUnit", language_cfg.framework_label),
        ("Restaurants.API.IntegrationTests", language_cfg.namespace_hint),
        ("`PeopleAPI.IntegrationTests`", f"`{language_cfg.namespace_hint}`"),
        ("PeopleAPI.IntegrationTests", language_cfg.namespace_hint),
    ]
    for old, new in replacements:
        text = text.replace(old, new)

    if "<open_api_here>" in text:
        text = text.replace("<open_api_here>", payload.combined_text)

    if template_name.startswith("3_"):
        text = replace_openapi_example_block(text, payload.combined_text)

    group_idx = determine_group_index(template_name, len(groups))
    selected_group = groups[group_idx] if groups else "default"
    if "group: XPTO" in text:
        text = text.replace("group: XPTO", f"group: {selected_group}")

    if "exceto XYZ" in text:
        excluded = ", ".join(groups[:group_idx]) or "os grupos já convertidos"
        text = text.replace("exceto XYZ", f"exceto {excluded}")

    # Remove placeholders que não fazem sentido após substituições
    text = text.replace("sobre XYZ apenas", "")
    text = text.replace("sobre XYZ", "")

    return text


def determine_group_index(template_name: str, group_count: int) -> int:
    if group_count <= 0:
        return 0
    if template_name.startswith("4_"):
        return 0
    if template_name.startswith("5_"):
        return 1 if group_count > 1 else 0
    if template_name.startswith("6_"):
        if group_count > 2:
            return 2
        return group_count - 1
    return 0


# ---------------------------------------------------------------------------
# Clonagem e detecção de build
# ---------------------------------------------------------------------------


def clone_repository(record: ProjectRecord, dest: Path, dry_run: bool) -> None:
    if dest.exists() and any(dest.iterdir()):
        print(f"[INFO] Repositório já clonado em {dest}, pulando clone.")
        return
    ensure_dir(dest.parent)
    run_command(["git", "clone", record.repo_url or f"https://github.com/{record.full_name}.git", str(dest)], dry_run=dry_run)


def detect_build_system(repo_dir: Path) -> str:
    if (repo_dir / "pom.xml").exists():
        return "maven"
    if (repo_dir / "build.gradle.kts").exists():
        return "gradle-kts"
    if (repo_dir / "build.gradle").exists():
        return "gradle"
    return "unknown"


# ---------------------------------------------------------------------------
# LLM Processor
# ---------------------------------------------------------------------------


def run_llm_processor(
    llm_processor_dir: Path,
    prompts_dir: Path,
    output_dir: Path,
    llm: str,
    dry_run: bool,
    max_retries: int,
    retry_wait: float,
    enable_retry: bool,
    token_limit_handler: Optional[Callable[[int, int], bool]] = None,
) -> None:
    attempt = 0

    while True:
        attempt += 1
        cmd = [
            sys.executable,
            "main.py",
            f"--prompts-dir={str(prompts_dir)}",
            "--system-command-file=0_system_command.txt",
            f"--output-dir={str(output_dir)}",
            f"--llms={llm}",
        ]
        printable = " ".join(cmd)
        if dry_run:
            print(f"[DRY-RUN] {printable} (cwd={llm_processor_dir})")
            return

        try:
            subprocess.run(
                cmd,
                cwd=str(llm_processor_dir),
                text=True,
                capture_output=True,
                check=True,
            )
            return
        except subprocess.CalledProcessError as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            combined = f"{stdout}\n{stderr}".strip()
            if token_limit_handler:
                token_match = TOKEN_LIMIT_REGEX.search(combined)
                is_token_error = "429" in combined
                if token_match and is_token_error:
                    limit_tokens = int(token_match.group("limit"))
                    requested_tokens = int(token_match.group("requested"))
                    should_retry = token_limit_handler(limit_tokens, requested_tokens)
                    if should_retry:
                        if attempt > 0:
                            attempt -= 1
                        continue
            rate_limited = "rate limit" in combined.lower() or "429" in combined

            if not enable_retry or attempt > max_retries or not rate_limited:
                if combined:
                    print(combined)
                raise

            wait_seconds = retry_wait
            match = re.search(r"Please try again in ([0-9.]+)s", combined)
            if match:
                wait_seconds = float(match.group(1))

            print(
                f"[WARN] LLM Processor atingiu rate limit (tentativa {attempt}/{max_retries}). "
                f"Aguardando {wait_seconds:.1f}s antes de tentar novamente."
            )
            time.sleep(wait_seconds)


def extract_code_from_output(file_path: Path) -> str:
    """
    Extrai apenas o conteúdo de código dos arquivos gerados pelo LLM.
    Se houver blocos delimitados por ``` usa apenas o interior; caso contrário retorna o texto integral.
    """

    raw = file_path.read_text(encoding="utf-8", errors="ignore")
    lines = raw.splitlines()
    capturing = False
    saw_fence = False
    buffer: List[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            capturing = not capturing
            saw_fence = True
            continue
        if capturing:
            buffer.append(line)

    if saw_fence and buffer:
        return "\n".join(buffer).strip() + "\n"
    return raw.strip() + "\n"


def copy_generated_tests(
    layout_paths: Dict[str, Path],
    language_configs: Sequence[LanguagePromptConfig],
    overwrite: bool,
) -> Dict[str, Any]:
    repo_dir = layout_paths["repo"]
    total_written = 0
    test_metadata_path = repo_dir / TEST_NAME_METADATA_FILE
    mappings: Dict[str, Dict[str, str]] = {}
    java_tests: List[Path] = []

    for cfg in language_configs:
        output_dir = layout_paths[cfg.output_key]
        if not output_dir.exists():
            continue

        candidates = sorted(p for p in output_dir.glob("*.txt") if p.is_file())
        if not candidates:
            continue

        dest_dir = repo_dir / cfg.test_dir_relative
        ensure_dir(dest_dir)
        written_for_lang = 0
        lang_map: Dict[str, str] = {}

        def next_available_name(base_hint: str, extension: str, existing: set[str]) -> str:
            base = base_hint or "teste_gerado"
            sanitized = "".join(ch.lower() if ch.isalnum() else "_" for ch in base).strip("_")
            sanitized = sanitized or "teste_gerado"
            counter = 0
            while True:
                candidate = f"{sanitized}_{counter:03d}{extension}"
                if candidate not in existing:
                    existing.add(candidate)
                    return candidate
                counter += 1

        existing_targets = {p.name for p in dest_dir.glob(f"*{cfg.test_extension}") if p.is_file()}

        for index, source in enumerate(candidates):
            try:
                code = extract_code_from_output(source)
            except Exception as exc:
                print(f"[WARN] Não foi possível extrair código de {source}: {exc}")
                continue

            if not code.strip():
                continue

            base_hint = source.stem.replace("gpt_", "teste_")

            dest_name = next_available_name(base_hint, cfg.test_extension, existing_targets)
            dest_path = dest_dir / dest_name

            if dest_path.exists() and not overwrite:
                print(f"[INFO] Arquivo {dest_path} já existe. Use --overwrite-tests para sobrescrever (pulando).")
                continue

            dest_path.write_text(code, encoding="utf-8")
            written_for_lang += 1
            total_written += 1
            lang_map[str(source)] = str(dest_path)

        if written_for_lang:
            print(f"[INFO] Copiados {written_for_lang} arquivos gerados para {dest_dir}")
            mappings[cfg.slug] = lang_map
            if cfg.slug == "java":
                java_tests.extend(dest_dir.glob("*" + cfg.test_extension))
        else:
            print(f"[WARN] Nenhum teste válido foi copiado para {dest_dir}")

    if total_written == 0:
        print("[WARN] Nenhum arquivo de teste foi copiado. Verifique se os outputs existem ou utilize --run-llm antes.")
    else:
        test_metadata_path.write_text(json.dumps(mappings, indent=2), encoding="utf-8")
        print(f"[INFO] Mapeamento dos testes gerados salvo em {test_metadata_path}")

    return {
        "mappings": mappings,
        "java_tests": java_tests,
    }


def select_latest_java_test(java_mappings: Mapping[str, str]) -> Optional[Path]:
    """Retorna apenas o teste Java associado ao último output (gpt_6)."""

    if not java_mappings:
        return None

    sorted_items = sorted(java_mappings.items(), key=lambda item: item[0])
    for source, dest in reversed(sorted_items):
        if re.search(r"gpt_6_", Path(source).name):
            return Path(dest)

    # Fallback: caso o gpt_6 não exista, usa o último disponível.
    return Path(sorted_items[-1][1])


def run_metrics_setup(repo_dir: Path, build_system: str, dry_run: bool) -> None:
    if not SETUP_METRICS_SCRIPT.exists():
        raise FileNotFoundError(f"Script de métricas não encontrado em {SETUP_METRICS_SCRIPT}")

    build_flag = build_system if build_system in {"maven", "gradle", "gradle-kts"} else None
    cmd = [
        sys.executable,
        str(SETUP_METRICS_SCRIPT),
        f"--project-dir={str(repo_dir)}",
    ]
    if build_flag:
        cmd.append(f"--build-system={build_flag}")

    print(f"[INFO] Configurando métricas ({build_flag or 'auto'}) para {repo_dir}")
    run_command(cmd, dry_run=dry_run)


def build_metric_commands(repo_dir: Path, build_system: str) -> Dict[str, MetricCommand]:
    wrapper = None
    normalized = build_system
    if build_system in {"gradle", "gradle-kts"}:
        wrapper = "./gradlew" if (repo_dir / "gradlew").exists() else "gradle"
        normalized = "gradle"
    elif build_system == "maven":
        wrapper = "mvn"
        normalized = "maven"
    else:
        wrapper = "mvn"
        normalized = "maven"
        print("[WARN] Build system desconhecido; usando comandos Maven como fallback.")

    coverage_cmd = MetricCommand(
        display=f"{wrapper} test",
        argv=[wrapper, "test"],
    )
    pitest_args = (
        [wrapper, "org.pitest:pitest-maven:mutationCoverage"]
        if normalized == "maven"
        else [wrapper, "pitest"]
    )
    pitest_cmd = MetricCommand(
        display=" ".join(pitest_args),
        argv=pitest_args,
    )
    return {"coverage": coverage_cmd, "pitest": pitest_cmd}


def run_metric_cli(command: MetricCommand, cwd: Path, log_path: Path, dry_run: bool) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    printable = command.display
    print(f"[INFO] Executando comando de métricas: {printable}")
    if dry_run:
        log_path.write_text(f"[DRY-RUN] {printable}\n", encoding="utf-8")
        return

    with log_path.open("w", encoding="utf-8") as log_handle:
        result = subprocess.run(
            command.argv,
            cwd=str(cwd),
            text=True,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
    if result.returncode != 0:
        raise MetricCommandError(printable, log_path, result.returncode)


def start_backend_service(
    command: str,
    cwd: Path,
    dry_run: bool,
) -> Optional[subprocess.Popen]:
    if not command:
        return None

    print(f"[INFO] Iniciando backend com comando: {command}")
    if dry_run:
        return None

    process = subprocess.Popen(
        command,
        cwd=str(cwd),
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return process


def wait_for_backend(url: str, timeout_seconds: int) -> bool:
    if not url:
        return True

    import urllib.request
    import urllib.error
    import time

    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if 200 <= response.status < 500:
                    print(f"[INFO] Backend respondeu em {url} com status {response.status}")
                    return True
        except urllib.error.URLError as err:
            print(f"[INFO] Aguardando backend em {url}: {err}")
        time.sleep(3)
    return False


def convert_java_tests(
    repo_dir: Path,
    java_tests: Sequence[Path],
    llm_processor_dir: Path,
    llm: str,
    dry_run: bool,
) -> None:
    if not java_tests:
        print("[INFO] Nenhum teste Java para converter.")
        return

    script = Path(__file__).resolve().parent / "convert_java_http_tests.py"
    if not script.exists():
        print(f"[WARN] Script de conversão não encontrado em {script}.")
        return

    for test_path in java_tests:
        converted_path = test_path.with_name(f"{test_path.stem}_convertido{test_path.suffix}")
        cmd = [
            sys.executable,
            str(script),
            f"--repo-dir={str(repo_dir)}",
            f"--test-file={str(test_path)}",
            f"--output-file={str(converted_path)}",
            f"--llm-processor-dir={str(llm_processor_dir)}",
            f"--llm={llm}",
        ]
        if dry_run:
            print(f"[DRY-RUN] {' '.join(cmd)}")
            continue

        print(f"[INFO] Convertendo {test_path.name} para chamadas diretas.")
        result = subprocess.run(cmd, text=True)
        if result.returncode != 0:
            print(f"[WARN] Conversão falhou para {test_path} (status {result.returncode}).")



# ---------------------------------------------------------------------------
# Pipeline principal
# ---------------------------------------------------------------------------


def process_projects(
    args: argparse.Namespace,
    language_configs: Sequence[LanguagePromptConfig],
) -> None:
    projects = load_projects(Path(args.input), args.max_projects)
    llm_dir = Path(args.llm_processor_dir).resolve()
    projects_root = Path(args.projects_dir).resolve()

    for idx, record in enumerate(projects, start=1):
        print(f"\n=== Projeto #{idx}: {record.full_name} ===")
        layout = prepare_project_layout(projects_root, idx, record)

        clone_repository(record, layout["repo"], args.dry_run or args.skip_clone)
        payload_cache = write_prompt_packages(layout, record, language_configs)
        token_budget_overrides: Dict[str, int] = {}
        token_adjustments: Dict[str, int] = {}

        build = detect_build_system(layout["repo"])
        print(f"[INFO] Build system detectado: {build}")

        def build_token_limit_handler(language_cfg: LanguagePromptConfig):
            def handler(limit_tokens: int, requested_tokens: int) -> bool:
                adjustments = token_adjustments.get(language_cfg.slug, 0)
                if adjustments >= MAX_TOKEN_LIMIT_ADJUSTMENTS:
                    print(
                        f"[WARN] Limite máximo de ajustes de tokens atingido para {language_cfg.display_label}."
                    )
                    return False

                current_budget = token_budget_overrides.get(language_cfg.slug, MAX_PROMPT_TOKENS)
                if current_budget <= MIN_PROMPT_TOKEN_BUDGET:
                    print(
                        f"[WARN] Orçamento de tokens mínimo alcançado para {language_cfg.display_label}; não é possível reduzir mais."
                    )
                    return False

                new_budget = compute_reduced_token_budget(
                    current_budget=current_budget,
                    limit_tokens=limit_tokens,
                    requested_tokens=requested_tokens,
                )
                if new_budget < MIN_PROMPT_TOKEN_BUDGET:
                    print(
                        f"[WARN] Novo orçamento calculado ({new_budget}) ficaria abaixo do mínimo permitido para {language_cfg.display_label}."
                    )
                    return False

                token_adjustments[language_cfg.slug] = adjustments + 1
                token_budget_overrides[language_cfg.slug] = new_budget
                print(
                    f"[INFO] Reduzindo limite de tokens para {language_cfg.display_label}: {current_budget} -> {new_budget} (limit {limit_tokens}, requested {requested_tokens})."
                )
                write_prompt_packages(
                    layout_paths=layout,
                    record=record,
                    language_configs=[language_cfg],
                    token_budget_overrides={language_cfg.slug: new_budget},
                    force_rewrite=True,
                    payload=payload_cache,
                )
                return True

            return handler

        if args.run_llm:
            for cfg in language_configs:
                print(f"[INFO] Executando llm-processor para {cfg.display_label} ({record.full_name})")
                try:
                    run_llm_processor(
                        llm_processor_dir=llm_dir,
                        prompts_dir=layout[cfg.prompt_key],
                        output_dir=layout[cfg.output_key],
                        llm=args.llm,
                        token_limit_handler=build_token_limit_handler(cfg),
                        dry_run=args.dry_run,
                        max_retries=args.llm_retries,
                        retry_wait=args.llm_retry_wait,
                        enable_retry=not args.no_llm_retry,
                    )
                except Exception as exc:
                    print(
                        f"[WARN] Falha ao executar llm-processor para {cfg.display_label} ({record.full_name}): {exc}"
                    )
                    print("[INFO] Prosseguindo com o pipeline mesmo após erro no LLM.")
                    continue

        java_conversion_input = {"java_tests": []}
        if not args.skip_copy_tests:
            java_conversion_input = copy_generated_tests(layout, language_configs, args.overwrite_tests)

        java_mappings = java_conversion_input.get("mappings", {}).get("java", {})
        selected_java_test = select_latest_java_test(java_mappings or {})

        if args.convert_java_tests:
            if selected_java_test:
                convert_java_tests(
                    repo_dir=layout["repo"],
                    java_tests=[selected_java_test],
                    llm_processor_dir=Path(args.llm_processor_dir).resolve(),
                    llm=args.llm,
                    dry_run=args.dry_run,
                )
            else:
                print("[INFO] Nenhum teste elegível (gpt_6) encontrado para conversão.")

        metric_commands = build_metric_commands(layout["repo"], build)

        backend_process = None
        try:
            if args.start_backend:
                backend_process = start_backend_service(args.start_backend, layout["repo"], args.dry_run)
                if backend_process and args.backend_health_url:
                    ready = wait_for_backend(args.backend_health_url, args.backend_wait_seconds)
                    if not ready:
                        raise RuntimeError(
                            f"Backend não respondeu em {args.backend_health_url} dentro de {args.backend_wait_seconds}s."
                        )
            if args.setup_metrics:
                try:
                    run_metrics_setup(layout["repo"], build, args.dry_run)
                except Exception as exc:
                    print(f"[WARN] Não foi possível configurar métricas: {exc}")

            if args.run_coverage:
                log_path = layout["metrics"] / "coverage-cli.log"
                run_metric_cli(metric_commands["coverage"], layout["repo"], log_path, args.dry_run)

            if args.run_pitest:
                log_path = layout["metrics"] / "pitest.log"
                run_metric_cli(metric_commands["pitest"], layout["repo"], log_path, args.dry_run)
        except MetricCommandError as exc:
            print(f"[WARN] {exc}")
            print("[INFO] Prosseguindo para o próximo projeto após falha nas métricas.")
            continue
        finally:
            if backend_process:
                print("[INFO] Encerrando backend auxiliar.")
                backend_process.terminate()
                try:
                    backend_process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    backend_process.kill()

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Orquestrador do pipeline de pesquisa (projetos Java).")
    parser.add_argument("--input", default="selecao_java.csv", help="CSV gerado pela mineração (padrão: selecao_java.csv).")
    parser.add_argument("--projects-dir", default="../projects", help="Diretório raiz onde os projetos serão criados.")
    parser.add_argument("--llm-processor-dir", default="../llm-processor", help="Caminho para o diretório do llm-processor.")
    parser.add_argument("--llm", default="gpt", help="Identificador do LLM (padrão: gpt).")
    parser.add_argument(
        "--log-file",
        default=str((REPO_ROOT / "pipeline.log")),
        help="Arquivo .log único para registrar toda a saída do pipeline (padrão: pipeline.log na raiz do repositório).",
    )
    parser.add_argument("--max-projects", type=int, default=10, help="Número máximo de projetos a processar.")
    parser.add_argument(
        "--languages",
        default="java",
        help="Lista de linguagens (separadas por vírgula) para gerar prompts (ex.: java,python para incluir PyTest).",
    )
    parser.add_argument("--run-llm", action="store_true", help="Executa o llm-processor após preparar os prompts.")
    parser.add_argument(
        "--setup-metrics",
        action="store_true",
        help="Executa o script setup_java_metrics.py para configurar cobertura e PITest no projeto clonado.",
    )
    parser.add_argument(
        "--run-coverage",
        action="store_true",
        help="Executa `mvn test`/`gradle test` no repositório para capturar cobertura via CLI.",
    )
    parser.add_argument(
        "--run-pitest",
        action="store_true",
        help="Executa o comando de mutation testing (mvn pitest / gradle pitest) e salva os logs.",
    )
    parser.add_argument(
        "--skip-copy-tests",
        action="store_true",
        help="Desabilita a cópia automática dos outputs para o diretório de testes.",
    )
    parser.add_argument(
        "--start-backend",
        default="",
        help="Comando opcional para iniciar o backend antes de rodar os testes (ex.: './gradlew bootRun').",
    )
    parser.add_argument(
        "--backend-health-url",
        default="",
        help="URL que será verificada para garantir que o backend HTTP está no ar antes dos testes.",
    )
    parser.add_argument(
        "--backend-wait-seconds",
        type=int,
        default=60,
        help="Tempo máximo (em segundos) para aguardar o backend ficar disponível.",
    )
    parser.add_argument(
        "--llm-retries",
        type=int,
        default=3,
        help="Número máximo de tentativas de retry quando o LLM retornar rate limit.",
    )
    parser.add_argument(
        "--llm-retry-wait",
        type=float,
        default=5.0,
        help="Tempo (em segundos) de espera base antes de tentar novamente o LLM quando rate limit ocorrer.",
    )
    parser.add_argument(
        "--no-llm-retry",
        action="store_true",
        help="Desabilita o retry automático do LLM em caso de rate limit.",
    )
    parser.add_argument(
        "--convert-java-tests",
        action="store_true",
        help="Converte os testes REST Assured gerados para chamadas diretas aos controllers.",
    )
    parser.add_argument(
        "--overwrite-tests",
        action="store_true",
        help="Sobrescreve arquivos teste_gerado_*.java/.py existentes ao copiar os outputs.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Apenas imprime os comandos (não executa).")
    parser.add_argument("--skip-clone", action="store_true", help="Não executa git clone (assume diretórios já existentes).")
    return parser


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()

    log_file = Path(args.log_file).expanduser()
    if not log_file.is_absolute():
        log_file = (Path.cwd() / log_file).resolve()
    else:
        log_file = log_file.resolve()
    configure_pipeline_logger(log_file)

    try:
        language_configs = resolve_language_configs(args.languages)
    except ValueError as exc:
        print(f"[ERRO] {exc}", file=sys.stderr)
        sys.exit(1)
    try:
        process_projects(args, language_configs)
        print("\nPipeline concluído. Consulte os diretórios em projects/ para outputs e logs.")
    except Exception as exc:
        print(f"\n[ERRO] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

