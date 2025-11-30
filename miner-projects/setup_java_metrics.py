#!/usr/bin/env python3
"""
setup_java_metrics.py
=====================

Auxiliar para configurar rapidamente o plugin de mutation testing (PITest)
em projetos Java Maven ou Gradle. A cobertura de código fica por conta do
JUnit dentro da IDE (IntelliJ/Eclipse), portanto não há mais injeção de
JaCoCo/CLI.

Uso típico:

    python setup_java_metrics.py \
        --project-dir ../projects/java-project-01-foo/repo \
        --build-system auto

O script:
- Detecta `pom.xml`, `build.gradle` ou `build.gradle.kts`;
- Injeta o plugin/configuração padrão do PITest caso não exista;
- Cria `metrics/README.md` com instruções: cobertura via IDE + comando PITest.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Tuple

PITEST_PLUGIN = """
            <plugin>
                <groupId>org.pitest</groupId>
                <artifactId>pitest-maven</artifactId>
                <version>{pitest_version}</version>
                <configuration>
                    <targetClasses>
                        <param>{target_classes}</param>
                    </targetClasses>
                    <targetTests>
                        <param>{target_tests}</param>
                    </targetTests>
                    <reportsDirectory>${{project.basedir}}/target/pitest-reports</reportsDirectory>
                    <outputFormats>
                        <param>XML</param>
                        <param>HTML</param>
                    </outputFormats>
                </configuration>
            </plugin>
"""

GRADLE_PITEST_BLOCK_GROOVY = """
pitest {
    pitestVersion = "%(pitest_version)s"
    junit5PluginVersion = "%(pitest_junit_plugin)s"
    targetClasses = ["%(target_classes)s"]
    targetTests = ["%(target_tests)s"]
    outputFormats = ["XML", "HTML"]
    coverageThreshold = %(coverage_threshold)s
}
"""

GRADLE_PITEST_BLOCK_KTS = """
pitest {
    pitestVersion = "%(pitest_version)s"
    junit5PluginVersion = "%(pitest_junit_plugin)s"
    targetClasses.set(listOf("%(target_classes)s"))
    targetTests.set(listOf("%(target_tests)s"))
    outputFormats.set(listOf("XML", "HTML"))
    coverageThreshold = %(coverage_threshold)s
}
"""

README_TEMPLATE = """# Métricas configuradas

- Build system: {build_system}
- Cobertura: executar JUnit com cobertura direto pela IDE (exportar XML para `metrics/coverage-ide.xml`).
- Cobertura (CLI/JUnit 5): `{coverage_command}`
- PITest: versão {pitest_version}

## Como executar

1. Abrir na IDE e rodar *Run Tests with Coverage*.
2. Exportar o XML de cobertura (IntelliJ: Run > Show Coverage > Export).
3. Cobertura/JUnit 5 via CLI:
```
{coverage_command}
```
4. Para mutation score (PITest):
```
{pitest_command}
```

Relatórios do PITest: `build/reports/pitest` (Gradle) ou `target/pitest-reports` (Maven)
"""


def detect_build_system(project_dir: Path) -> Tuple[str, Path]:
    pom = project_dir / "pom.xml"
    gradle = project_dir / "build.gradle"
    gradle_kts = project_dir / "build.gradle.kts"
    if pom.exists():
        return "maven", pom
    if gradle.exists():
        return "gradle", gradle
    if gradle_kts.exists():
        return "gradle-kts", gradle_kts
    raise FileNotFoundError("Nenhum arquivo de build Maven/Gradle encontrado.")


def inject_block(file_path: Path, marker: str, block: str, wrap_build: bool = False) -> bool:
    """
    Insere `block` antes de `marker`. Se o marker não existir e `wrap_build`
    for True, cria a seção <build><plugins>.
    Retorna True se o arquivo foi alterado.
    """

    text = file_path.read_text(encoding="utf-8")
    if block.strip() in text:
        return False

    if marker in text:
        updated = text.replace(marker, f"{block}\n{marker}")
    elif wrap_build:
        build_block = f"""
    <build>
        <plugins>
{block}
        </plugins>
    </build>
"""
        updated = text.replace("</project>", f"{build_block}\n</project>")
    else:
        updated = text + f"\n{block}\n"

    file_path.write_text(updated, encoding="utf-8")
    return True


def ensure_maven_pitest(pom_path: Path, pitest_version: str, target_classes: str, target_tests: str) -> bool:
    plugins_marker = "</plugins>"
    return inject_block(
        pom_path,
        plugins_marker,
        PITEST_PLUGIN.format(
            pitest_version=pitest_version,
            target_classes=target_classes,
            target_tests=target_tests,
        ),
        wrap_build=True,
    )


def _insert_after_plugins_block(text: str, line: str) -> str:
    marker = "plugins {"
    idx = text.find(marker)
    if idx == -1:
        return text
    insert_pos = idx + len(marker)
    return text[:insert_pos] + f"\n{line}" + text[insert_pos:]


def ensure_gradle_pitest(build_file: Path, pitest_version: str, target_classes: str, target_tests: str, kts: bool) -> bool:
    text = build_file.read_text(encoding="utf-8")
    updated = text

    if "plugins {" not in updated:
        updated = f"plugins {{\n}}\n\n{updated}"

    pitest_identifier = 'id("info.solidsoft.pitest")' if kts else "id 'info.solidsoft.pitest'"

    pitest_line_value = f'{pitest_identifier} version "1.15.0"' if kts else "id 'info.solidsoft.pitest' version '1.15.0'"
    pitest_line = f"    {pitest_line_value}"
    if "info.solidsoft.pitest" not in updated:
        updated = _insert_after_plugins_block(updated, pitest_line)

    if "pitest {" not in updated:
        block = (GRADLE_PITEST_BLOCK_KTS if kts else GRADLE_PITEST_BLOCK_GROOVY) % {
            "pitest_version": pitest_version,
            "pitest_junit_plugin": "1.2.1",
            "target_classes": target_classes,
            "target_tests": target_tests,
            "coverage_threshold": 70,
        }
        updated += f"\n{block}\n"

    if updated != text:
        build_file.write_text(updated, encoding="utf-8")
        return True
    return False


def select_cli_commands(project_dir: Path, build_system: str) -> Tuple[str, str, str]:
    if build_system == "maven":
        return "mvn test", "mvn org.pitest:pitest-maven:mutationCoverage", "maven"

    if build_system in {"gradle", "gradle-kts"}:
        wrapper = "./gradlew" if (project_dir.parent / "gradlew").exists() or (project_dir / "gradlew").exists() else "gradle"
        return f"{wrapper} test", f"{wrapper} pitest", "gradle"

    # fallback
    return "mvn test", "mvn org.pitest:pitest-maven:mutationCoverage", build_system


def write_metrics_readme(
    project_dir: Path,
    build_system: str,
    pitest_version: str,
    coverage_command: str,
    pitest_command: str,
) -> None:
    metrics_dir = project_dir.parent / "metrics"
    metrics_dir.mkdir(exist_ok=True, parents=True)
    readme = metrics_dir / "README.md"
    readme.write_text(
        README_TEMPLATE.format(
            build_system=build_system,
            pitest_version=pitest_version,
            coverage_command=coverage_command,
            pitest_command=pitest_command,
        ),
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Configura automaticamente o plugin PITest.")
    parser.add_argument("--project-dir", required=True, help="Diretório do repositório Java.")
    parser.add_argument("--build-system", choices=["auto", "maven", "gradle", "gradle-kts"], default="auto")
    parser.add_argument("--pitest-version", default="1.15.0")
    parser.add_argument("--target-classes", default="com.*")
    parser.add_argument("--target-tests", default="*Test")
    args = parser.parse_args()

    project_dir = Path(args.project_dir).resolve()
    if args.build_system == "auto":
        build_system, build_file = detect_build_system(project_dir)
    else:
        build_system = args.build_system
        build_file = project_dir / ("pom.xml" if build_system == "maven" else "build.gradle.kts" if build_system == "gradle-kts" else "build.gradle")

    print(f"[INFO] Configurando métricas no projeto {project_dir} ({build_system}).")

    if build_system == "maven":
        changed = ensure_maven_pitest(
            build_file,
            args.pitest_version,
            args.target_classes,
            args.target_tests,
        )
    else:
        changed = ensure_gradle_pitest(
            build_file,
            args.pitest_version,
            args.target_classes,
            args.target_tests,
            kts=(build_system == "gradle-kts"),
        )

    coverage_command, pitest_command, reported_build = select_cli_commands(project_dir, build_system)
    write_metrics_readme(project_dir, reported_build, args.pitest_version, coverage_command, pitest_command)

    metrics_config = {
        "project_dir": str(project_dir),
        "build_file": str(build_file),
        "build_system": build_system,
        "pitest_version": args.pitest_version,
        "target_classes": args.target_classes,
        "target_tests": args.target_tests,
        "changes_applied": changed,
        "coverage_command": coverage_command,
        "pitest_command": pitest_command,
    }
    config_path = project_dir.parent / "metrics" / "metrics_config.json"
    config_path.write_text(json.dumps(metrics_config, indent=2), encoding="utf-8")

    print("[INFO] Configuração concluída. Consulte metrics/README.md para comandos de execução.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERRO] {exc}", file=sys.stderr)
        sys.exit(1)


