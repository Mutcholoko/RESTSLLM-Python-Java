#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Seleção automática de repositórios GitHub para Geração de Testes Postman com LLMs e OpenAPI.

Critérios R1 (Triagem Documental):
  1. Licença aberta (livre reuso, permite alteração e reprodução)
  2. Arquivo OpenAPI obrigatório (openapi.yaml OU swagger.json) e válido
  3. Código-fonte presente (não apenas especificações)
  4. Repositório não arquivado
  5. Popularidade: >= min_stars (priorização não exclusiva)

Critérios R2 (Probe de Executabilidade):
  - Exclui projetos Docker-only sem hints de build/test local
  - Verifica que o projeto tem estrutura executável (código-fonte já verificado em R1)

Saídas:
  - selecao.jsonl : registros completos
  - selecao.csv   : resumo tabular
  - shortlist.csv : candidatos recomendados (pós R2-probe)

Segurança:
  - Não executa código de terceiros; só leitura via API GitHub.
  - R2-probe é estática (detecção de arquivos de configuração/build).
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import sys
import time
from dataclasses import dataclass, asdict
from typing import Dict, List, Optional, Tuple, Set

import requests
from requests.adapters import HTTPAdapter, Retry
from tqdm import tqdm
import yaml

GITHUB_API = "https://api.github.com"

# ---------- Data models ----------

@dataclass
class RepoMeta:
    full_name: str
    repo_id: int
    html_url: str
    archived: bool
    stargazers_count: int
    pushed_at: str
    license_spdx: Optional[str]
    default_branch: str
    languages: Dict[str, int]

@dataclass
class OpenAPIHit:
    path: str
    sha: str
    size: int
    ok: bool
    version: Optional[str]
    reason: Optional[str]

@dataclass
class Decision:
    r1: str
    r1_reasons: List[str]
    r2: str
    r2_reasons: List[str]
    final: str
    final_reasons: List[str]
    domain_bucket: Optional[str]
    size_bucket: Optional[str]

# ---------- GitHub HTTP ----------

def make_session(token: str, timeout_s: int, max_retries: int) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "Accept": "application/vnd.github.text-match+json, application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "repo-selection-automator/1.0",
    })
    retry = Retry(
        total=max_retries,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.request_timeout_s = timeout_s  # custom attr
    return s

# Controle de rate limit (sem paralelismo, não precisa de locks)
_last_request_time = 0
_min_request_interval = 0.1  # 100ms entre requisições
_secondary_rate_limit_attempts = 0

def gh_get(s: requests.Session, url: str, params: Dict = None) -> requests.Response:
    global _last_request_time, _min_request_interval, _secondary_rate_limit_attempts
    
    # Throttling básico: evitar bursts de requisições
    elapsed = time.time() - _last_request_time
    if elapsed < _min_request_interval:
        time.sleep(_min_request_interval - elapsed)
    _last_request_time = time.time()
    
    r = s.get(url, params=params, timeout=s.request_timeout_s)
    
    # Tratar rate limit (429 = Too Many Requests, 403 pode ser rate limit secundário)
    if r.status_code == 429:
        reset = int(r.headers.get("X-RateLimit-Reset", "0"))
        sleep_s = max(0, reset - int(time.time()) + 2)
        if sleep_s > 0:
            tqdm.write(f">> Rate limit primário atingido. Aguardando {sleep_s}s...", file=sys.stderr)
            time.sleep(sleep_s)
        r = s.get(url, params=params, timeout=s.request_timeout_s)
    elif r.status_code == 403:
        # Rate limit secundário (abuse detection) ou forbidden
        if "rate limit" in r.text.lower() or "abuse" in r.text.lower() or "secondary rate limit" in r.text.lower():
            # Rate limit secundário: backoff exponencial
            _secondary_rate_limit_attempts += 1
            # Backoff exponencial: 60s, 120s, 240s, 300s (max)
            sleep_s = min(60 * (2 ** min(_secondary_rate_limit_attempts - 1, 2)), 300)
            # Aumentar intervalo mínimo entre requisições após rate limit secundário
            _min_request_interval = min(1.0, _min_request_interval * 1.5)
            
            tqdm.write(f">> Rate limit secundário detectado (tentativa {_secondary_rate_limit_attempts}). Aguardando {sleep_s}s...", file=sys.stderr)
            tqdm.write(f">> Intervalo mínimo aumentado para {_min_request_interval:.2f}s entre requisições", file=sys.stderr)
            time.sleep(sleep_s)
            r = s.get(url, params=params, timeout=s.request_timeout_s)
        # Se ainda for 403 mas não for rate limit, pode ser acesso negado - retornar como está
    return r

# ---------- Core helpers ----------

def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)

def code_search_queries(cfg: dict, min_stars: int) -> List[str]:
    """
    CORREÇÃO:
    - NÃO usar language:* em /search/code (OpenAPI é YAML/JSON).
    - NÃO usar stars:* em /search/code (não é suportado).
    - Buscar por filename e archived:false; filtrar por estrelas e linguagem
      depois, com metadados do repositório (R1).
    """
    queries = []
    for fn in cfg.get("openapi_filenames", []):
        # Query simples e ampla; a triagem (R1) filtra o resto.
        queries.append(f"filename:{fn} archived:false")
    # Em casos raros, alguns repos não usam os nomes canônicos; adiciona fallback textual:
    queries.append('in:file "openapi" "paths" extension:yaml archived:false')
    queries.append('in:file "swagger" "paths" extension:json archived:false')
    return queries

def buscar_candidatos(s: requests.Session, q: str, page_size: int, max_repos: int) -> Set[Tuple[str, int]]:
    seen: Set[Tuple[str, int]] = set()
    page = 1
    while True:
        params = {"q": q, "per_page": page_size, "page": page}
        r = gh_get(s, f"{GITHUB_API}/search/code", params)
        if r.status_code != 200:
            print(f"  Erro na API GitHub (status {r.status_code}): {r.text[:200]}", file=sys.stderr)
            break
        data = r.json()
        # Verificar se há erros na resposta
        if "errors" in data:
            for err in data["errors"]:
                print(f"  Erro na query: {err.get('message', 'unknown')}", file=sys.stderr)
            break
        items = data.get("items", [])
        total_count = data.get("total_count", 0)
        
        if page == 1:
            print(f"  Resultados encontrados: {total_count} | Items retornados: {len(items)}", file=sys.stderr)
            print(f"  RateLimit: {r.headers.get('X-RateLimit-Remaining')}/{r.headers.get('X-RateLimit-Limit')} reset@{r.headers.get('X-RateLimit-Reset')}", file=sys.stderr)
        
        if not items:
            break
            
        for it in items:
            repo = it.get("repository", {})
            full_name = repo.get("full_name")
            repo_id = repo.get("id")
            if full_name and repo_id:
                seen.add((full_name, repo_id))
        # removido o corte prematuro — coleta tudo e corta depois da análise
        # salvaguarda para não coletar infinitamente
        if len(seen) >= max_repos * 2:
            break
        if "next" not in r.links:
            break
        page += 1
    return seen

def repo_search_queries(cfg: dict, min_stars: int) -> List[str]:
    """
    Queries amplas por repositório; depois confirmamos OpenAPI na árvore.
    - Busca por "openapi"/"swagger" no README e nos tópicos.
    - Usa stars:>= (aqui é suportado).
    """
    stars_q = f"stars:>={min_stars}" if min_stars and min_stars > 0 else ""
    queries = []
    # README
    queries.append(f'openapi in:readme archived:false {stars_q}'.strip())
    queries.append(f'swagger in:readme archived:false {stars_q}'.strip())
    # Tópicos
    queries.append(f'topic:openapi archived:false {stars_q}'.strip())
    queries.append(f'topic:swagger archived:false {stars_q}'.strip())
    # Misto
    queries.append(f'"openapi.yaml" in:readme archived:false {stars_q}'.strip())
    queries.append(f'"swagger.json" in:readme archived:false {stars_q}'.strip())
    return queries

def buscar_repos_por_repo_search(s: requests.Session, q: str, page_size: int, max_repos: int) -> Set[Tuple[str, int]]:
    seen: Set[Tuple[str, int]] = set()
    page = 1
    while True:
        params = {"q": q, "per_page": page_size, "page": page}
        r = gh_get(s, f"{GITHUB_API}/search/repositories", params)
        if r.status_code != 200:
            print(f"  [repo-search] Erro {r.status_code}: {r.text[:200]}", file=sys.stderr)
            break
        data = r.json()
        total_count = data.get("total_count", 0)
        items = data.get("items", [])
        if page == 1:
            print(f"  [repo-search] Resultados: {total_count} | Items: {len(items)} | Query: {q}", file=sys.stderr)
        if not items:
            break
        for it in items:
            full_name = it.get("full_name")
            repo_id = it.get("id")
            if full_name and repo_id:
                seen.add((full_name, repo_id))
        # removido o corte prematuro — coleta tudo e corta depois da análise
        # salvaguarda para não coletar infinitamente
        if len(seen) >= max_repos * 2:
            break
        if "next" not in r.links:
            break
        page += 1
    return seen

def quick_prefilter_repo(meta: RepoMeta, cfg: dict) -> bool:
    """Prefiltro rápido: verifica licença, estrelas e arquivado antes da análise pesada"""
    if cfg.get("prefilter_require_license", True):
        if not meta.license_spdx or meta.license_spdx not in set(cfg["license_whitelist_spdx"]):
            return False
    if cfg.get("prefilter_exclude_archived", True) and meta.archived:
        return False
    if meta.stargazers_count < int(cfg.get("prefilter_min_stars", 0)):
        return False
    return True

def quick_prefilter_repo_debug(meta: RepoMeta, cfg: dict) -> Tuple[bool, List[str]]:
    """Versão debug do prefiltro que retorna razões de rejeição"""
    reasons = []
    if cfg.get("prefilter_require_license", True):
        if not meta.license_spdx or meta.license_spdx not in set(cfg["license_whitelist_spdx"]):
            reasons.append(f"license:{meta.license_spdx or 'none'}")
    if cfg.get("prefilter_exclude_archived", True) and meta.archived:
        reasons.append("archived")
    if meta.stargazers_count < int(cfg.get("prefilter_min_stars", 0)):
        reasons.append(f"stars:{meta.stargazers_count}<{cfg.get('prefilter_min_stars', 0)}")
    return len(reasons) == 0, reasons

def coletar_repo(s: requests.Session, full_name: str) -> Optional[RepoMeta]:
    r = gh_get(s, f"{GITHUB_API}/repos/{full_name}")
    if r.status_code != 200:
        return None
    j = r.json()
    license_spdx = None
    if j.get("license"):
        spdx = j["license"].get("spdx_id")
        license_spdx = None if spdx == "NOASSERTION" else spdx
    # languages
    lr = gh_get(s, j["languages_url"])
    languages = lr.json() if lr.status_code == 200 else {}
    return RepoMeta(
        full_name=j["full_name"],
        repo_id=j["id"],
        html_url=j["html_url"],
        archived=j["archived"],
        stargazers_count=j["stargazers_count"],
        pushed_at=j["pushed_at"],
        license_spdx=license_spdx,
        default_branch=j.get("default_branch", "main"),
        languages=languages,
    )

def tree_walk(s: requests.Session, full_name: str, branch: str) -> List[dict]:
    tr = gh_get(s, f"{GITHUB_API}/repos/{full_name}/git/trees/{branch}", params={"recursive": "1"})
    if tr.status_code != 200:
        return []
    return tr.json().get("tree", [])

def blob_text(s: requests.Session, full_name: str, path: str) -> Optional[str]:
    r = gh_get(s, f"{GITHUB_API}/repos/{full_name}/contents/{path}")
    if r.status_code != 200:
        return None
    j = r.json()
    if j.get("encoding") == "base64":
        return base64.b64decode(j.get("content", "")).decode("utf-8", errors="replace")
    url = j.get("download_url")
    if url:
        r2 = gh_get(s, url)
        if r2.status_code == 200:
            return r2.text
    return None

def localizar_openapi(cfg: dict, tree: List[dict]) -> List[Tuple[str, str, int]]:
    hits = []
    fn_set = set([f.lower() for f in cfg["openapi_filenames"]])
    for n in tree:
        if n.get("type") != "blob":
            continue
        p = n.get("path", "")
        if p.lower().split("/")[-1] in fn_set:
            hits.append((p, n.get("sha"), n.get("size", 0)))
    return hits

def validar_openapi_text(text: str) -> Tuple[bool, Optional[str], Optional[str]]:
    try:
        if text.strip().startswith("{"):
            obj = json.loads(text)
        else:
            obj = yaml.safe_load(text)
        if not isinstance(obj, dict):
            return False, None, "not_dict"
        if "openapi" in obj:
            ov = str(obj["openapi"])
            return True, "3.x" if ov.startswith("3.") else ov, None
        if "swagger" in obj:
            sv = str(obj["swagger"])
            if sv.startswith("2."):
                return True, "2.0", None
        return False, None, "no_version_field"
    except Exception as e:
        return False, None, f"parse_error:{type(e).__name__}"

def first_language(langs: Dict[str, int]) -> Optional[str]:
    if not langs:
        return None
    return sorted(langs.items(), key=lambda kv: kv[1], reverse=True)[0][0]

def bucket_size(cfg: dict, tree: List[dict]) -> str:
    files = [n for n in tree if n.get("type") == "blob"]
    count = len(files)
    if count <= cfg["size_buckets"]["small_max_files"]:
        return "small"
    if count <= cfg["size_buckets"]["medium_max_files"]:
        return "medium"
    return "large"

def infer_domain(cfg: dict, tree: List[dict], readme_text: Optional[str]) -> Optional[str]:
    corpus = " ".join([n.get("path", "") for n in tree])
    if readme_text:
        corpus += " " + readme_text.lower()
    for bucket, kws in cfg.get("domain_keywords", {}).items():
        for kw in kws:
            if kw.lower() in corpus.lower():
                return bucket
    return None

def probe_r2(cfg: dict, tree: List[dict], lang_top1: Optional[str], package_json_text: Optional[str]) -> Tuple[str, List[str]]:
    """
    Verifica executabilidade básica SEM rodar código:
      - Exclui projetos Docker-only sem hints de build/test local
      - Aceita projetos com código-fonte (já verificado em R1) e estrutura executável
      - NÃO exige infraestrutura de testes (basta ter código-fonte e expor endpoints REST)
    """
    paths = [n.get("path", "").lower() for n in tree if n.get("type") == "blob"]
    reasons: List[str] = []

    # Red flags Docker-only
    red = any(any(flag.lower() in p for flag in cfg["docker_only_redflags"]) for p in paths)

    # Hints de build/execução local (não necessariamente testes)
    # Python hints (requirements, setup, etc.)
    py_hits = any(any(h.lower() in p for h in cfg.get("python_hints", [])) for p in paths)
    # JS hints (package.json, etc.)
    js_hits = any(any(h.lower() in p for h in cfg.get("js_hints", [])) for p in paths)

    # Scripts em package.json
    has_js_scripts = False
    if package_json_text:
        try:
            pj = json.loads(package_json_text)
            scripts = pj.get("scripts", {})
            if isinstance(scripts, dict):
                has_js_scripts = any(k in scripts for k in ["test", "start", "dev", "build"])
        except Exception:
            pass

    # Java hints (Maven, Gradle)
    java_hits = any(
        any(j.lower() in p for j in ["pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle"])
        for p in paths
    )

    # Decisão
    # Caso 1: Docker-only sem qualquer hint local -> reprova
    if red and not (py_hits or js_hits or has_js_scripts or java_hits):
        return "exclude", ["E:docker_only_blackbox"]

    # Caso 2: Se não é Docker-only, aceita o projeto
    # (R1 já verificou que tem código-fonte e OpenAPI válido)
    # NÃO exige infraestrutura de testes - basta ter código-fonte e expor endpoints REST
    
    # Adiciona razões informativas quando disponíveis
    if lang_top1 in cfg["prefer_languages"]:
        if py_hits:
            reasons.append("I:python_build_infra_detected")
        if js_hits or has_js_scripts:
            reasons.append("I:js_build_infra_detected")
        if java_hits:
            reasons.append("I:java_build_infra_detected")
    elif lang_top1 in cfg["accept_languages"]:
        if py_hits or js_hits or has_js_scripts or java_hits:
            reasons.append("I:accepted_lang_with_build_hints")
    
    # Se passou pela verificação de Docker-only, inclui
    # (não precisa mais exigir sinais de testes - código-fonte já verificado em R1)
    return "include", reasons if reasons else ["I:has_source_code_not_docker_only"]

def verificar_codigo_fonte(tree: List[dict]) -> bool:
    """
    Verifica se há código-fonte além de apenas especificações.
    Critério obrigatório: repositório deve conter código-fonte.
    """
    code_extensions = {".py", ".java"}
    spec_extensions = {".yaml", ".yml", ".json", ".md", ".txt", ".rst", ".adoc"}
    
    code_files = 0
    for item in tree:
        if item.get("type") != "blob":
            continue
        path = item.get("path", "").lower()
        # Ignorar arquivos de especificação e documentação
        if any(path.endswith(ext) for ext in spec_extensions):
            continue
        # Contar arquivos de código
        if any(path.endswith(ext) for ext in code_extensions):
            code_files += 1
    
    return code_files > 0

def analisar_repo(s: requests.Session, meta: RepoMeta, cfg: dict) -> Optional[dict]:
    """
    Análise completa (R1 completo + R2 probe).
    Retorna dicionário com todos os dados do repositório ou None em caso de erro.
    """
    try:
        tree = tree_walk(s, meta.full_name, meta.default_branch)
        
        # localizar OpenAPI
        openapi_hits_raw = localizar_openapi(cfg, tree)
        openapi_hits: List[OpenAPIHit] = []
        
        # baixar só até achar 1 válido (poupa requests)
        for path, sha, size in openapi_hits_raw:
            if size > 5_000_000:
                openapi_hits.append(OpenAPIHit(path, sha, size, False, None, "too_large"))
                continue
            text = blob_text(s, meta.full_name, path)
            if text is None:
                openapi_hits.append(OpenAPIHit(path, sha, size, False, None, "fetch_error"))
                continue
            ok, ver, reason = validar_openapi_text(text)
            openapi_hits.append(OpenAPIHit(path, sha, size, ok, ver, reason))
            if ok:
                break
        
        # linguagem
        lang_top1 = first_language(meta.languages)
        
        # domínio (heurística) e tamanho
        readme = blob_text(s, meta.full_name, "README.md") or blob_text(s, meta.full_name, "readme.md")
        domain_bucket = infer_domain(cfg, tree, readme)
        size_b = bucket_size(cfg, tree)
        
        # package.json (JS)
        pkg_json_text = blob_text(s, meta.full_name, "package.json")
        
        # R2-probe (estático)
        r2_status = probe_r2(cfg, tree, lang_top1, pkg_json_text)
        
        # Decisão final (aplica R1+R2)
        decision = decidir(cfg, meta, openapi_hits, tree, r2_status, domain_bucket, size_b)
        
        return {
            "repo": asdict(meta),
            "lang_top1": lang_top1,
            "openapi_hits": [asdict(h) for h in openapi_hits],
            "decision": asdict(decision),
        }
    except Exception:
        # Log erro mas não quebra o processo paralelo
        return None

def decidir(cfg: dict, repo: RepoMeta, openapi_hits: List[OpenAPIHit], tree: List[dict],
            r2_status: Tuple[str, List[str]], domain_bucket: Optional[str], size_b: str) -> Decision:
    """
    Aplica os critérios R1 de seleção:
    1. Licença aberta (livre reuso)
    2. Repositório não arquivado (configurável via prefilter_exclude_archived)
    3. Popularidade (>= min_stars, não exclusivo)
    4. Arquivo OpenAPI obrigatório (openapi.yaml OU swagger.json) e válido
    5. Código-fonte presente (obrigatório, não apenas specs)
    """
    r1_reasons = []
    # 1. Licença aberta (livre reuso)
    if not repo.license_spdx or repo.license_spdx not in set(cfg["license_whitelist_spdx"]):
        r1_reasons.append("E:license_missing_or_unapproved")
    # 2. Repositório arquivado (configurável)
    if cfg.get("prefilter_exclude_archived", True) and repo.archived:
        r1_reasons.append("E:repo_archived")
    # 3. Popularidade (priorização não exclusiva)
    if repo.stargazers_count < int(cfg["min_stars"]):
        r1_reasons.append(f"E:stars_below_{cfg['min_stars']}")
    # 4. Arquivo OpenAPI obrigatório e válido
    if not openapi_hits:
        r1_reasons.append("E:no_openapi_file")
    elif not any(h.ok for h in openapi_hits):
        r1_reasons.append("E:openapi_invalid_or_unreadable")
    # 5. Código-fonte presente (obrigatório)
    if not verificar_codigo_fonte(tree):
        r1_reasons.append("E:no_source_code_only_specs")

    r1_dec = "exclude" if r1_reasons else "include"

    # R2
    r2_dec, r2_reasons = r2_status

    # Final: incluir se r1==include e r2==include
    if r1_dec == "include" and r2_dec == "include":
        final = "include"
        final_reasons = ["I:r1_ok_r2_ok"]
    else:
        final = "exclude"
        final_reasons = (r1_reasons or []) + (r2_reasons or [])
    return Decision(
        r1=r1_dec, r1_reasons=r1_reasons,
        r2=r2_dec, r2_reasons=r2_reasons,
        final=final, final_reasons=final_reasons,
        domain_bucket=domain_bucket, size_bucket=size_b
    )

# ---------- Persistência ----------

def write_rows(prefix: str, records: List[dict]) -> None:
    jsonl_path = f"{prefix}.jsonl"
    csv_path = f"{prefix}.csv"
    with open(jsonl_path, "w", encoding="utf-8") as jf:
        for r in records:
            jf.write(json.dumps(r, ensure_ascii=False) + "\n")
    headers = [
        "full_name","repo_url","license_spdx","stars","pushed_at","archived",
        "lang_top1","openapi_paths","openapi_versions","openapi_status",
        "r1","r1_reasons","r2","r2_reasons","final","final_reasons",
        "domain_bucket","size_bucket"
    ]
    with open(csv_path, "w", newline="", encoding="utf-8") as cf:
        w = csv.writer(cf)
        w.writerow(headers)
        for r in records:
            w.writerow([
                r["repo"]["full_name"], r["repo"]["html_url"],
                r["repo"]["license_spdx"] or "", r["repo"]["stargazers_count"],
                r["repo"]["pushed_at"], r["repo"]["archived"],
                r["lang_top1"] or "",
                ";".join([h["path"] for h in r["openapi_hits"]]),
                ";".join([h["version"] or "" for h in r["openapi_hits"]]),
                ";".join([("ok" if h["ok"] else (h["reason"] or "invalid")) for h in r["openapi_hits"]]),
                r["decision"]["r1"], ";".join(r["decision"]["r1_reasons"]),
                r["decision"]["r2"], ";".join(r["decision"]["r2_reasons"]),
                r["decision"]["final"], ";".join(r["decision"]["final_reasons"]),
                r["decision"]["domain_bucket"] or "", r["decision"]["size_bucket"] or "",
            ])

def write_shortlist(records: List[dict], out_path: str, cfg: dict) -> None:
    # Filtrar apenas linguagens em accept_languages (Python e Java)
    accept_langs = set(cfg.get("accept_languages", []))
    excluded_by_lang: Dict[str, int] = {}
    total_included = 0
    total_excluded_final = 0
    total_excluded_lang = 0
    
    by_domain: Dict[str, List[dict]] = {}
    for r in records:
        if r["decision"]["final"] != "include":
            total_excluded_final += 1
            continue
        lang_top1 = r.get("lang_top1")
        if not lang_top1 or lang_top1 not in accept_langs:
            excluded_by_lang[lang_top1 or "None"] = excluded_by_lang.get(lang_top1 or "None", 0) + 1
            total_excluded_lang += 1
            continue
        total_included += 1
        dom = r["decision"]["domain_bucket"] or "unknown"
        by_domain.setdefault(dom, []).append(r)
    
    rows = []
    for dom, rs in by_domain.items():
        # prioriza linguagens preferidas e tamanhos diversos
        preferred = [x for x in rs if x["lang_top1"] in cfg["prefer_languages"]]
        others = [x for x in rs if x["lang_top1"] not in cfg["prefer_languages"]]
        chosen = preferred[:cfg["max_per_domain"]] + others[:max(0, cfg["max_per_domain"] - len(preferred))]
        for r in chosen:
            rows.append({
                "domain": dom,
                "repo": r["repo"]["full_name"],
                "url": r["repo"]["html_url"],
                "lang_top1": r["lang_top1"],
                "size_bucket": r["decision"]["size_bucket"],
                "openapi_paths": ";".join([h["path"] for h in r["openapi_hits"]]),
                "openapi_versions": ";".join([h["version"] or "" for h in r["openapi_hits"]]),
            })
    
    # Log estatísticas
    print(f">> Shortlist: {total_included} repos incluídos (lang em accept_languages), {total_excluded_final} excluídos (final!=include), {total_excluded_lang} excluídos (lang não aceita)", file=sys.stderr)
    if excluded_by_lang:
        print(">> Linguagens excluídas da shortlist:", file=sys.stderr)
        for lang, count in sorted(excluded_by_lang.items(), key=lambda x: -x[1]):
            print(f"  - {lang}: {count}", file=sys.stderr)
    print(f">> Shortlist final: {len(rows)} repositórios escritos em {out_path}", file=sys.stderr)
    
    # grava
    headers = ["domain","repo","url","lang_top1","size_bucket","openapi_paths","openapi_versions"]
    with open(out_path, "w", newline="", encoding="utf-8") as cf:
        w = csv.writer(cf)
        w.writerow(headers)
        for row in rows:
            w.writerow([row[h] for h in headers])

def write_rejected(records: List[dict], out_path: str, cfg: dict) -> None:
    """Escreve CSV com todos os repositórios rejeitados e motivos"""
    accept_langs = set(cfg.get("accept_languages", []))
    rejected_rows = []
    
    for r in records:
        decision = r.get("decision", {})
        final = decision.get("final", "unknown")
        
        # Incluir todos os excluídos (final != "include")
        if final != "include":
            lang_top1 = r.get("lang_top1") or ""
            lang_rejected = lang_top1 and lang_top1 not in accept_langs
            
            rejected_rows.append({
                "repo": r["repo"]["full_name"],
                "url": r["repo"]["html_url"],
                "lang_top1": lang_top1,
                "stars": r["repo"]["stargazers_count"],
                "license": r["repo"].get("license_spdx") or "",
                "archived": r["repo"].get("archived", False),
                "r1_status": decision.get("r1", ""),
                "r1_reasons": "; ".join(decision.get("r1_reasons", [])),
                "r2_status": decision.get("r2", ""),
                "r2_reasons": "; ".join(decision.get("r2_reasons", [])),
                "final_status": final,
                "final_reasons": "; ".join(decision.get("final_reasons", [])),
                "lang_rejected": "SIM" if lang_rejected else "NÃO",
                "domain_bucket": decision.get("domain_bucket") or "",
                "size_bucket": decision.get("size_bucket") or "",
                "openapi_paths": "; ".join([h["path"] for h in r.get("openapi_hits", [])]),
                "openapi_versions": "; ".join([h.get("version") or "" for h in r.get("openapi_hits", []) if h.get("version")]),
            })
    
    # Ordenar por estrelas (decrescente) para ver os mais populares primeiro
    rejected_rows.sort(key=lambda x: x["stars"], reverse=True)
    
    headers = [
        "repo", "url", "lang_top1", "stars", "license", "archived",
        "r1_status", "r1_reasons", "r2_status", "r2_reasons",
        "final_status", "final_reasons", "lang_rejected",
        "domain_bucket", "size_bucket", "openapi_paths", "openapi_versions"
    ]
    
    with open(out_path, "w", newline="", encoding="utf-8") as cf:
        w = csv.writer(cf)
        w.writerow(headers)
        for row in rejected_rows:
            w.writerow([row[h] for h in headers])
    
    print(f">> Rejeitados: {len(rejected_rows)} repositórios escritos em {out_path}", file=sys.stderr)

# ---------- CLI ----------

def main():
    parser = argparse.ArgumentParser(description="Seleção automática de repositórios com OpenAPI.")
    parser.add_argument("--config", default="selecao_config.yaml")
    parser.add_argument("--out-prefix", default="selecao", dest="out_prefix")
    args = parser.parse_args()

    cfg = load_config(args.config)
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        print("Defina GITHUB_TOKEN no ambiente.", file=sys.stderr)
        sys.exit(2)

    s = make_session(token, timeout_s=int(cfg["request_timeout_s"]), max_retries=int(cfg["max_retries"]))
    queries = code_search_queries(cfg, int(cfg["min_stars"]))

    print(">> Buscando candidatos por OpenAPI (modo padrão: /search/repositories)…")
    repos = set()

    # 1. Busca direta em repositórios (modo padrão)
    rqueries = repo_search_queries(cfg, int(cfg["min_stars"]))
    for rq in rqueries:
        repos |= buscar_repos_por_repo_search(s, rq, cfg["search_page_size"], int(cfg["max_repos"]))
    print(f">> Candidatos encontrados via /search/repositories: {len(repos)}")

    # 2. (Opcional) complementa com /search/code se habilitado no YAML
    if cfg.get("enable_code_search", False):
        print(">> Complementando via /search/code…", file=sys.stderr)
        for q in queries:
            repos |= buscar_candidatos(s, q, cfg["search_page_size"], int(cfg["max_repos"]))
        print(f">> Total final de candidatos (merge): {len(repos)}")

    # Limitar universo bruto (max_candidates) para não esmagar o rate limit
    max_candidates = int(cfg.get("max_candidates", 2000))
    repos = list(sorted(repos))[:max_candidates]
    
    print(f">> Iniciando PREFILTRO rápido (licença/estrelas/arquivado) para {len(repos)} candidatos…")
    
    # Inicializar sessão única (sem paralelismo)
    s = make_session(token, timeout_s=int(cfg["request_timeout_s"]), max_retries=int(cfg["max_retries"]))
    
    # Prefiltro sequencial
    prefiltered: List[RepoMeta] = []
    completed = 0
    errored = 0
    rejected = 0
    rejection_reasons: Dict[str, int] = {}
    
    print(">> Processamento sequencial (evita rate limit)...")
    with tqdm(total=len(repos), desc="Prefiltro (metadados)") as pbar:
        for full_name, _ in repos:
            try:
                meta = coletar_repo(s, full_name)
                if not meta:
                    rejected += 1
                    rejection_reasons["fetch_failed"] = rejection_reasons.get("fetch_failed", 0) + 1
                    pbar.update(1)
                    continue
                passed, reasons = quick_prefilter_repo_debug(meta, cfg)
                if passed:
                    prefiltered.append(meta)
                else:
                    rejected += 1
                    # Contar razões de rejeição
                    for reason in reasons:
                        rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1
                    # Log detalhes dos primeiros 3 rejeitados para debug
                    if rejected <= 3:
                        tqdm.write(f"  Exemplo rejeitado: {meta.full_name} - razões: {', '.join(reasons)} | stars: {meta.stargazers_count} | licença: {meta.license_spdx or 'none'} | arquivado: {meta.archived}", file=sys.stderr)
                completed += 1
            except Exception as e:
                errored += 1
                # Log apenas periodicamente para não poluir
                if errored == 1 or errored % 50 == 0:
                    tqdm.write(f">> Erro no prefiltro ({errored} total): {type(e).__name__}", file=sys.stderr)
            finally:
                pbar.update(1)
        
        # Exibir estatísticas do prefiltro
        tqdm.write(f">> Prefiltro: {completed} processados, {len(prefiltered)} passaram, {rejected} rejeitados, {errored} erros", file=sys.stderr)
        if rejection_reasons:
            tqdm.write(">> Razões de rejeição:", file=sys.stderr)
            for reason, count in sorted(rejection_reasons.items(), key=lambda x: -x[1])[:10]:
                tqdm.write(f"  - {reason}: {count}", file=sys.stderr)
    
    print(f">> Após PREFILTRO: {len(prefiltered)} repositórios permanecem.")
    
    # Ordenar prefiltered para favorecer diversidade mínima (ex: por linguagem/popularidade)
    prefiltered_sorted = sorted(prefiltered, key=lambda m: (-m.stargazers_count, m.full_name))
    
    # Análise paralela (até max_analisados, mas tenta garantir alguns válidos)
    max_final = int(cfg.get("max_analisados", 200))
    target_valid = cfg.get("target_valid_repos", None)  # Opcional: continuar até encontrar N válidos
    records: List[dict] = []
    
    print(f">> Análise sequencial (até {max_final} repos analisados)…")
    r1_rejection_stats: Dict[str, int] = {}
    r2_rejection_stats: Dict[str, int] = {}
    
    analyzed_count = 0
    valid_count = 0
    
    with tqdm(total=min(len(prefiltered_sorted), max_final), desc="R1+R2") as pbar:
        for meta in prefiltered_sorted:
            if analyzed_count >= max_final:
                break
            
            try:
                rec = analisar_repo(s, meta, cfg)
                if rec:
                    records.append(rec)
                    analyzed_count += 1
                    pbar.update(1)
                    
                    # Contar válidos (final == include)
                    if rec.get("decision", {}).get("final") == "include":
                        valid_count += 1
                    
                    # Coletar estatísticas de rejeição
                    decision = rec.get("decision", {})
                    if decision.get("r1") == "exclude":
                        for reason in decision.get("r1_reasons", []):
                            r1_rejection_stats[reason] = r1_rejection_stats.get(reason, 0) + 1
                    if decision.get("r2") == "exclude":
                        for reason in decision.get("r2_reasons", []):
                            r2_rejection_stats[reason] = r2_rejection_stats.get(reason, 0) + 1
                    
                    # Se tiver target_valid e já atingiu, pode parar cedo
                    if target_valid and valid_count >= target_valid:
                        tqdm.write(f">> {valid_count} repositórios válidos encontrados. Continuando até {max_final} analisados...", file=sys.stderr)
            except Exception as e:
                print(f"  Erro na análise: {e}", file=sys.stderr)
    
    tqdm.write(f">> Análise: {analyzed_count} analisados, {valid_count} válidos (final=include)", file=sys.stderr)
    
    # Exibir estatísticas de rejeição
    if r1_rejection_stats:
        tqdm.write(">> Razões de rejeição R1:", file=sys.stderr)
        for reason, count in sorted(r1_rejection_stats.items(), key=lambda x: -x[1])[:10]:
            tqdm.write(f"  - {reason}: {count}", file=sys.stderr)
    if r2_rejection_stats:
        tqdm.write(">> Razões de rejeição R2:", file=sys.stderr)
        for reason, count in sorted(r2_rejection_stats.items(), key=lambda x: -x[1])[:10]:
            tqdm.write(f"  - {reason}: {count}", file=sys.stderr)

    # Persistência
    write_rows(args.out_prefix, records)
    write_shortlist(records, f"{args.out_prefix}_shortlist.csv", cfg)
    write_rejected(records, f"{args.out_prefix}_rejected.csv", cfg)

    inc = sum(1 for r in records if r["decision"]["final"] == "include")
    exc = len(records) - inc
    print(f">> Final: include={inc} | exclude={exc}")
    print(f">> Saídas: {args.out_prefix}.jsonl ; {args.out_prefix}.csv ; {args.out_prefix}_shortlist.csv ; {args.out_prefix}_rejected.csv")

if __name__ == "__main__":
    main()

