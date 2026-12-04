"""Register metadata, `CSafeLoader` YAML I/O, monotonic code minting, and retirement."""

from __future__ import annotations

import copy
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

from . import limits
from .codes_meta import (
    _load_retired_map,
    _load_settled_runs,
    _serialize_retired_tombstones,
    append_recorded_exceptions as append_recorded_exceptions,
    load_recorded_exceptions as load_recorded_exceptions,
)
from .docsmap import (
    CompletenessReport as CompletenessReport,
    load_claims_from_docsmap,
    save_docsmap_json,
    validate_register_completeness as validate_register_completeness,
)
from .git_io import (
    YAML_DUMPER as YAML_DUMPER,
    YAML_LOADER as YAML_LOADER,
    RegisterLock,
    load_yaml_if_exists,
    make_register_lock,
    resolve_safe_repo_path,
    yaml_dump as yaml_dump,
    yaml_load as yaml_load,
)
from .schema import (
    CLAIM_CODE_RE,
    CLAIM_ID_RE,
    CODE_RE,
    ClaimState,
    Fact,
    FactsRegister,
    FactState,
    FactsValidationError,
    ProductScopeConfig,
    RetiredTombstone,
    SettledRunRecord,
)
from .seams import (
    load_seam_facts_for_codes,
    prefix_from_tool_doc,
    prefix_mismatch_error,
    resolve_product_prefix as resolve_product_prefix,
)
from .shards import fact_from_rows, is_untouched_fact, load_product_rows, normalize_surface, save_product_shards
from .staged import StagedFactsChange, atomic_write_text, dump_staged_change, load_staged_change, staged_runs_dir


class ParsedFactCode(NamedTuple):
    prefix: str
    surface: str
    kind: str
    number: int


@dataclass(frozen=True, kw_only=True, slots=True)
class _LoadedRepos:
    repos: dict[str, str]
    repo_slugs: dict[str, str]
    code_referenced_hash: str | None


@dataclass(frozen=True, kw_only=True, slots=True)
class _MergedCodesLeaves:
    leaves: dict[str, object]
    leaf_titles: dict[str, object]


def resolve_facts_root(facts_dir: Path) -> Path:
    if any((facts_dir / name).exists() for name in ("repos.yml", "public-tools.yml", "data")):
        return facts_dir
    nested = facts_dir / "facts"
    return nested if nested.is_dir() else facts_dir


def register_lock(facts_dir: Path, product: str) -> RegisterLock:
    facts_root = resolve_facts_root(facts_dir)
    return make_register_lock(staged_runs_dir(facts_root, product).parent, product)


def normalize_repo_key(repo: str, existing_repos: Mapping[str, str] | None = None) -> str:
    short = repo.strip().rsplit("/", 1)[-1]
    if short != "posthog.com":
        return short
    use_dot = bool(existing_repos and "posthog.com" in existing_repos and "posthog-com" not in existing_repos)
    return "posthog.com" if use_dot else "posthog-com"


def _default_repo_slug(repo_key: str) -> str:
    cleaned = repo_key.strip()
    if "/" in cleaned:
        return cleaned
    return "PostHog/posthog.com" if cleaned in ("posthog.com", "posthog-com") else f"PostHog/{cleaned}"


def repo_slug(repo_key: str, repo_slugs: Mapping[str, str] | None = None) -> str:
    if repo_slugs and (mapped := repo_slugs.get(repo_key)):
        return mapped
    return _default_repo_slug(repo_key)


def parse_fact_code(code: str) -> ParsedFactCode:
    if (match := CODE_RE.match(code.strip())) is None:
        raise FactsValidationError(f"Invalid fact code format: {code!r}")
    return ParsedFactCode(
        prefix=match.group(1), surface=match.group(2), kind=match.group(3), number=int(match.group(4))
    )


def _extract_excluded_globs(loaded: Mapping[str, object]) -> tuple[str, ...]:
    raw = loaded.get("excluded_patterns", loaded.get("exclusions"))
    return (
        tuple(
            i if isinstance(i, str) else str(i["pattern"])
            for i in raw
            if isinstance(i, str) or (isinstance(i, dict) and isinstance(i.get("pattern"), str))
        )
        if isinstance(raw, list)
        else ()
    )


def _extract_docs_roots(loaded: Mapping[str, object]) -> tuple[str, ...]:
    if isinstance((roots := loaded.get("docs_roots")), list) and roots:
        return tuple(str(r) for r in roots)
    dp = loaded.get("docs_path")
    return (f"contents/{dp.strip('/')}",) if isinstance(dp, str) and dp.strip("/") else ("contents/docs",)


def load_scope_config(facts_root: Path, product: str) -> tuple[ProductScopeConfig | None, int | None]:
    loaded = load_yaml_if_exists(
        facts_root / "outline" / product / "tool.yml", limits.MAX_YAML_FILE_BYTES, label="tool.yml"
    )
    if not isinstance(loaded, dict):
        return None, None
    rp, seams_raw, raw_width = loaded.get("repo_prefixes"), loaded.get("required_seams"), loaded.get("code_width")
    prefix = prefix_from_tool_doc(loaded) or resolve_product_prefix(facts_root, product) or "FACT"
    repo_prefixes = (
        {str(rk): tuple(str(p) for p in v) for rk, v in rp.items() if isinstance(v, list)}
        if isinstance(rp, dict)
        else {}
    )
    cfg = ProductScopeConfig(
        product=product,
        prefix=prefix,
        claim_prefix=prefix,
        docs_roots=_extract_docs_roots(loaded),
        repo_prefixes=repo_prefixes or None,
        required_seams=tuple(str(s) for s in seams_raw) if isinstance(seams_raw, list) else (),
        excluded_patterns=_extract_excluded_globs(loaded),
    )
    return cfg, (int(raw_width) if isinstance(raw_width, int) else None)


def _load_repos_yml(facts_root: Path) -> _LoadedRepos:
    repos_raw = load_yaml_if_exists(facts_root / "repos.yml", limits.MAX_YAML_FILE_BYTES, label="repos.yml")
    if not isinstance(repos_raw, dict):
        return _LoadedRepos(repos={}, repo_slugs={}, code_referenced_hash=None)
    repos: dict[str, str] = {}
    repo_slugs: dict[str, str] = {}
    code_ref_hash: str | None = None
    for k, v in repos_raw.items():
        ks = str(k)
        if ks == "codeReferencedHash":
            code_ref_hash = str(v) if isinstance(v, str) and v else None
        elif isinstance(v, dict):
            if isinstance(v.get("commit"), str) and v["commit"]:
                repos[ks] = str(v["commit"])
            if isinstance(v.get("repo"), str) and v["repo"]:
                repo_slugs[ks] = str(v["repo"])
        elif isinstance(v, str):
            repos[ks], repo_slugs[ks] = v, _default_repo_slug(ks)
    return _LoadedRepos(repos=repos, repo_slugs=repo_slugs, code_referenced_hash=code_ref_hash)


def _infer_code_width(explicit_width: int | None, all_codes: list[str]) -> int:
    if explicit_width is not None:
        return explicit_width
    return max((len(m.group(4)) for c in all_codes if (m := CODE_RE.match(c)) and m.group(3) == "F"), default=6)


def _infer_prefix(
    facts_root: Path,
    codes_dict: Mapping[str, object],
    scope_cfg: ProductScopeConfig | None,
    all_codes: list[str],
    product: str,
) -> str:
    if isinstance((tool_val := codes_dict.get("tool")), str) and tool_val:
        return tool_val
    if scope_cfg is not None and scope_cfg.prefix and scope_cfg.prefix != "FACT":
        return scope_cfg.prefix
    if (resolved := resolve_product_prefix(facts_root, product)) is not None:
        return resolved
    return next((m.group(1) for code in all_codes if (m := CODE_RE.match(code)) is not None), product.upper())


def apply_triaged_overlay(register: FactsRegister, triaged_json: str | None) -> None:
    if not triaged_json or not triaged_json.strip():
        return
    try:
        parsed = json.loads(triaged_json)
    except ValueError:
        return
    if not isinstance(parsed, dict):
        return
    fact_map = (("recheck_facts", FactState.RECHECK), ("stale_facts", FactState.STALE), ("gone_facts", FactState.GONE))
    for key, target in fact_map:
        raw_codes = parsed.get(key)
        for rc in raw_codes if isinstance(raw_codes, list) else ():
            if (f := register.facts.get(str(rc))) is not None and f.state == FactState.FRESH:
                register.facts[f.code] = replace(f, state=target, prev_state=FactState.FRESH)
    for key, claim_target in (("stale_claims", ClaimState.STALE), ("contradicted_claims", ClaimState.CONTRADICTED)):
        raw_cids = parsed.get(key)
        for cid in raw_cids if isinstance(raw_cids, list) else ():
            if (cl := register.claims.get(str(cid))) is not None and cl.state in (ClaimState.FRESH, ClaimState.STALE):
                register.claims[cl.claim_id] = replace(cl, state=claim_target, prev_state=cl.state)


def _load_staged_runs_map(facts_root: Path, product: str) -> dict[str, object]:
    runs_dir = staged_runs_dir(facts_root, product)
    return (
        {s.run_id: s for f in sorted(runs_dir.glob("*.json")) if (s := load_staged_change(f))}
        if runs_dir.is_dir()
        else {}
    )


def _overlay_product_pins(repos: dict[str, str], docsmap_meta: Mapping[str, object]) -> None:
    pins_raw = docsmap_meta.get("pins")
    if not isinstance(pins_raw, dict):
        return
    for rk, sha in pins_raw.items():
        if isinstance(sha, str) and sha.strip():
            repos[str(rk)] = sha.strip()


def load_register(
    facts_dir: Path,
    product: str,
    *,
    include_codes: bool = True,
    include_claims: bool = True,
    include_seams: bool = False,
    triaged_state_json: str | None = None,
) -> FactsRegister:
    facts_root = resolve_facts_root(facts_dir)
    shards_dir, codes_file = facts_root / "facts" / product, facts_root / "data" / f"{product}.codes.yml"
    if not shards_dir.is_dir() and not codes_file.is_file() and not (facts_root / "outline" / product).is_dir():
        raise FactsValidationError(f"Unknown product register: {product!r} under {facts_root}")
    scope_cfg, explicit_width = load_scope_config(facts_root, product)
    loaded_repos = _load_repos_yml(facts_root)
    repos = dict(loaded_repos.repos)
    load_codes = include_codes or (scope_cfg is None and codes_file.is_file())
    codes_raw = (
        load_yaml_if_exists(codes_file, limits.MAX_YAML_FILE_BYTES, label=codes_file.name) if load_codes else None
    )
    codes_dict: dict[str, object] = codes_raw if isinstance(codes_raw, dict) else {}
    live_raw, leaves_raw = codes_dict.get("live"), codes_dict.get("leaves")
    retired, settled_runs = (_load_retired_map(codes_dict), _load_settled_runs(codes_dict)) if load_codes else ({}, {})
    all_rows, rows_by_code = load_product_rows(shards_dir)
    facts: dict[str, Fact] = {code: fact_from_rows(code, rows) for code, rows in rows_by_code.items()}
    if include_claims:
        dm = load_claims_from_docsmap(facts_root, product, facts_root / "data" / f"{product}.docsmap.json")
        claims, claim_aliases, docsmap_meta, outline_refs = dm.claims, dm.aliases, dm.raw_docsmap, dm.outline_refs
        _overlay_product_pins(repos, docsmap_meta)
    else:
        claims, claim_aliases, docsmap_meta, outline_refs = {}, {}, {}, {}
    if (mismatch := prefix_mismatch_error(facts_root, product)) is not None:
        docsmap_meta["_prefix_mismatch"] = mismatch
    cross_codes = {c for cl in claims.values() for c in cl.cross_codes}
    seams = load_seam_facts_for_codes(facts_root, product, cross_codes) if include_seams and cross_codes else {}
    known_codes = [*facts, *retired, *(tuple(str(k) for k in leaves_raw) if isinstance(leaves_raw, dict) else ())]
    prefix = _infer_prefix(facts_root, codes_dict, scope_cfg, known_codes, product)
    register = FactsRegister(
        product=product,
        prefix=prefix,
        claim_prefix=prefix,
        code_width=_infer_code_width(explicit_width, known_codes),
        repos=repos,
        repo_slugs=dict(loaded_repos.repo_slugs),
        code_referenced_hash=loaded_repos.code_referenced_hash,
        structural_codes=[str(k) for k in live_raw] if isinstance(live_raw, dict) else [],
        facts=facts,
        fact_rows=tuple(all_rows),
        retired=retired,
        claims=claims,
        claim_aliases=claim_aliases,
        seams=seams,
        staged_runs=_load_staged_runs_map(facts_root, product),
        settled_runs=settled_runs,
        scope=scope_cfg,
        codes_meta=codes_dict,
        docsmap_meta=docsmap_meta,
        outline_refs=outline_refs,
        codes_loaded=load_codes,
        claims_loaded=include_claims,
    )
    apply_triaged_overlay(register, triaged_state_json)
    return register


def _save_repos_yml(facts_root: Path, register: FactsRegister) -> None:
    repos_file = facts_root / "repos.yml"
    existing_raw = load_yaml_if_exists(repos_file, limits.MAX_YAML_FILE_BYTES, label="repos.yml")
    repos_out: dict[str, object] = copy.deepcopy(existing_raw) if isinstance(existing_raw, dict) else {}
    for rk in dict.fromkeys((*register.repo_slugs, *register.repos)):
        if rk == "codeReferencedHash":
            continue
        slug = repo_slug(rk, register.repo_slugs)
        existing_entry = repos_out.get(rk)
        if isinstance(existing_entry, dict):
            existing_entry.setdefault("repo", slug)
        elif rk not in repos_out:
            repos_out[rk] = {"repo": slug}
    if register.code_referenced_hash is not None or "codeReferencedHash" in repos_out:
        repos_out["codeReferencedHash"] = register.code_referenced_hash
    atomic_write_text(repos_file, yaml_dump(repos_out))


def _merge_codes_leaves(codes_out: Mapping[str, object], register: FactsRegister) -> _MergedCodesLeaves:
    raw_l, raw_t = codes_out.get("leaves"), codes_out.get("leafTitles")
    leaves_dict: dict[str, object] = dict(raw_l) if isinstance(raw_l, dict) else {}
    leaf_titles: dict[str, object] = dict(raw_t) if isinstance(raw_t, dict) else {}
    for retired_code in register.retired:
        leaves_dict.pop(retired_code, None)
        leaf_titles.pop(retired_code, None)
    for code, fact in sorted(register.facts.items()):
        leaves_dict.setdefault(code, fact.leaf_key or code)
        if code not in leaf_titles or not is_untouched_fact(fact):
            leaf_titles[code] = fact.summary
    return _MergedCodesLeaves(leaves=leaves_dict, leaf_titles=leaf_titles)


def _save_codes_yml(facts_root: Path, register: FactsRegister) -> None:
    codes_file = facts_root / "data" / f"{register.product}.codes.yml"
    if not register.codes_loaded or not (
        register.codes_meta or codes_file.is_file() or register.retired or register.settled_runs
    ):
        return
    codes_out: dict[str, object] = copy.deepcopy(register.codes_meta) if register.codes_meta else {}
    codes_out.setdefault("version", 3)
    codes_out["tool"] = register.prefix
    raw_surfaces = codes_out.get("surfaces")
    surfaces = [str(s) for s in raw_surfaces] if isinstance(raw_surfaces, list) else []
    surfaces.extend(
        dict.fromkeys(f.surface.upper() for f in register.facts.values() if f.surface.upper() not in surfaces)
    )
    codes_out["surfaces"] = surfaces
    for key in ("live", "titles", "slugs"):
        codes_out.setdefault(key, {})
    merged = _merge_codes_leaves(codes_out, register)
    codes_out["leaves"], codes_out["leafTitles"] = merged.leaves, merged.leaf_titles
    codes_out.setdefault("retired", [])
    if register.retired or "retiredLeaves" in codes_out:
        codes_out["retiredLeaves"] = _serialize_retired_tombstones(register.retired)
    if register.settled_runs or "settledRuns" in codes_out:
        codes_out["settledRuns"] = {
            rid: {"pr": r.pr, "outcome": r.outcome.value, "settledAt": r.settled_at}
            for rid, r in sorted(register.settled_runs.items())
        }
    atomic_write_text(codes_file, yaml_dump(codes_out, allow_unicode=True))


def save_closed_run_only(facts_dir: Path, product: str, record: SettledRunRecord) -> None:
    with register_lock(facts_dir, product):
        codes_file = resolve_facts_root(facts_dir) / "data" / f"{product}.codes.yml"
        raw = load_yaml_if_exists(codes_file, limits.MAX_YAML_FILE_BYTES, label=codes_file.name)
        codes_out: dict[str, object] = dict(raw) if isinstance(raw, dict) else {}
        raw_settled = codes_out.get("settledRuns")
        settled_map: dict[str, object] = dict(raw_settled) if isinstance(raw_settled, dict) else {}
        settled_map[record.run_id] = {"pr": record.pr, "outcome": record.outcome.value, "settledAt": record.settled_at}
        codes_out["settledRuns"] = settled_map
        atomic_write_text(codes_file, yaml_dump(codes_out, allow_unicode=True))


def _sync_staged_run_files(facts_root: Path, register: FactsRegister, removed_run_ids: Collection[str]) -> None:
    runs_dir = staged_runs_dir(facts_root, register.product)
    if register.staged_runs:
        runs_dir.mkdir(parents=True, exist_ok=True)
        for run_id, staged in sorted(register.staged_runs.items()):
            if isinstance(staged, StagedFactsChange):
                dump_staged_change(staged, resolve_safe_repo_path(runs_dir, f"{run_id}.json"))
    if not runs_dir.is_dir():
        return
    to_remove = (set(removed_run_ids) | set(register.settled_runs)) - set(register.staged_runs)
    for run_id in sorted(to_remove):
        try:
            stale_file = resolve_safe_repo_path(runs_dir, f"{run_id}.json")
        except FactsValidationError:
            continue
        if stale_file.is_file():
            stale_file.unlink()


def save_register(facts_dir: Path, register: FactsRegister, *, removed_run_ids: Collection[str] = ()) -> None:
    with register_lock(facts_dir, register.product):
        facts_root = resolve_facts_root(facts_dir)
        _save_codes_yml(facts_root, register)
        save_product_shards(facts_root / "facts" / register.product, register)
        save_docsmap_json(facts_root, register)
        _sync_staged_run_files(facts_root, register, removed_run_ids)
        _save_repos_yml(facts_root, register)


def mint_fact_code(register: FactsRegister, surface: str, *, kind: str = "F", width: int | None = None) -> str:
    surf_up = normalize_surface(surface).upper()
    kind_up = kind.strip().upper()
    if not kind_up:
        raise FactsValidationError("Kind must be non-empty when minting a fact code.")
    hi, seen_width = 0, width or register.code_width
    leaves_raw = register.codes_meta.get("leaves")
    extra_leaves = tuple(str(k) for k in leaves_raw) if isinstance(leaves_raw, dict) else ()
    for existing in (*register.facts, *register.retired, *extra_leaves):
        if (match := CODE_RE.match(existing)) is not None and match.groups()[:3] == (register.prefix, surf_up, kind_up):
            hi = max(hi, int(match.group(4)))
            seen_width = max(seen_width, len(match.group(4))) if width is None else seen_width
    return f"{register.prefix}-{surf_up}-{kind_up}-{hi + 1:0{seen_width}d}"


def mint_claim_id(register: FactsRegister) -> str:
    prefix = register.prefix or register.product.upper()
    hi_code = width_code = hi_clm = width_clm = 0
    for cid in register.claims:
        if (mc := CLAIM_CODE_RE.match(cid)) is not None and mc.group(1) == prefix:
            hi_code, width_code = max(hi_code, int(mc.group(2))), max(width_code, len(mc.group(2)))
        elif (ml := CLAIM_ID_RE.match(cid)) is not None:
            hi_clm, width_clm = max(hi_clm, int(ml.group(1))), max(width_clm, len(ml.group(1)))
    if width_clm > 0 and width_code == 0:
        return f"CLM-{hi_clm + 1:0{max(3, width_clm)}d}"
    return f"{prefix}-ALL-C-{hi_code + 1:0{width_code or 6}d}"


def retire_fact_code(
    register: FactsRegister,
    code: str,
    *,
    reason: str,
    retired_at: str,
    replaced_by: str | None = None,
    run_id: str | None = None,
) -> tuple[RetiredTombstone, tuple[str, ...]]:
    fact = register.facts.get(code)
    if fact is None:
        raise FactsValidationError(f"Fact {code} is not live in register {register.product}.")
    if not reason.strip():
        raise FactsValidationError("Retirement reason must be non-empty.")
    if replaced_by is not None and replaced_by not in register.facts:
        raise FactsValidationError(f"Replacement code {replaced_by} does not exist in live/proposed facts.")
    del register.facts[code]
    tombstone = RetiredTombstone(
        code=code,
        surface=fact.surface,
        kind=fact.kind,
        summary=fact.summary,
        reason=reason.strip(),
        retired_at=retired_at,
        replaced_by=replaced_by,
        run_id=run_id,
        leaf_key=fact.leaf_key or code,
    )
    register.retired[code] = tombstone
    unbound: list[str] = []
    for cid, cl in list(register.claims.items()):
        if code not in cl.codes:
            continue
        rem = tuple(c for c in cl.codes if c != code)
        is_unbound = not rem
        if is_unbound:
            unbound.append(cid)
        ns = ClaimState.UNBOUND if is_unbound else (ClaimState.STALE if cl.state == ClaimState.FRESH else cl.state)
        register.claims[cid] = replace(cl, state=ns, codes=rem, prev_state=cl.state)
    return tombstone, tuple(unbound)
