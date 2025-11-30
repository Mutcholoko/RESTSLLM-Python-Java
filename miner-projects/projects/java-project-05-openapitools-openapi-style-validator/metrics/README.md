# Métricas configuradas

- Build system: gradle
- Cobertura: executar JUnit com cobertura direto pela IDE (exportar XML para `metrics/coverage-ide.xml`).
- Cobertura (CLI/JUnit 5): `./gradlew test`
- PITest: versão 1.15.0

## Como executar

1. Abrir na IDE e rodar *Run Tests with Coverage*.
2. Exportar o XML de cobertura (IntelliJ: Run > Show Coverage > Export).
3. Cobertura/JUnit 5 via CLI:
```
./gradlew test
```
4. Para mutation score (PITest):
```
./gradlew pitest
```

Relatórios do PITest: `build/reports/pitest` (Gradle) ou `target/pitest-reports` (Maven)
