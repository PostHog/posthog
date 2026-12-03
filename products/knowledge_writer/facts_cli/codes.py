"""Register metadata, `CSafeLoader` YAML I/O, monotonic code minting, and retirement."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from . import limits
from .docsmap import (
    CompletenessReport as CompletenessReport,
    load_claims_from_docsmap,
    save_docsmap_json,
    validate_register_completeness as validate_register_completeness,
)
from .git_io import (
    YAML_DUMPER as YAML_DUMPER,
    YAML_LOADER as YAML_LOADER,
    load_yaml_if_exists,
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
    RecordedException,
    RetiredTombstone,
    SettledRunRecord,
    SettleOutcome,
)
from .shards import fact_from_rows, is_untouched_fact, load_product_rows, load_seam_facts_for_codes, save_product_shards
from .staged import StagedFactsChange, atomic_write_text, dump_staged_change, load_staged_change, staged_runs_dir


def resolve_facts_root(facts_dir: Path) -> Path:
    if any((facts_dir / name).exists() for name in ("repos.yml", "public-tools.yml", "data")):
        return facts_dir
    nested = facts_dir / "facts"
    return nested if nested.is_dir() else facts_dir


def normalize_repo_key(repo: str, existing_repos: Mapping[str, str] | None = None) -> str:
    short = repo.strip().rsplit("/", 1)[-1]
    if short != "posthog.com":
        return short
    use_dot = bool(existing_repos and "posthog.com" in existing_repos and "posthog-com" not in existing_repos)
    return "posthog.com" if use_dot else "posthog-com"


def _default_repo_slug(repo_key: str) -> str:
    return "PostHog/posthog.com" if repo_key in ("posthog.com", "posthog-com") else f"PostHog/{repo_key}"


def repo_slug(repo_key: str, repo_slugs: Mapping[str, str]) -> str:
    return repo_slugs.get(repo_key) or _default_repo_slug(repo_key)


def parse_fact_code(code: str) -> tuple[str, str, str, int]:
    if (match := CODE_RE.match(code.strip())) is None:
        raise FactsValidationError(f"Invalid fact code format: {code!r}")
    return match.group(1), match.group(2), match.group(3), int(match.group(4))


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
    tf, rp, seams_raw, raw_width = (
        loaded.get("tool"),
        loaded.get("repo_prefixes"),
        loaded.get("required_seams"),
        loaded.get("code_width"),
    )
    prefix = (
        str(tf["code"])
        if isinstance(tf, dict) and isinstance(tf.get("code"), str)
        else (tf if isinstance(tf, str) and tf else str(loaded.get("prefix") or "FACT"))
    )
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


def _parse_retired_entry(entry: dict[str, object]) -> RetiredTombstone:
    code, surf_raw = str(entry["code"]), entry.get("surface")
    match = CODE_RE.match(code)
    surf = surf_raw.lower() if isinstance(surf_raw, str) and surf_raw else (match.group(2).lower() if match else "api")
    to_raw, rb, run_id = entry.get("to"), entry.get("replacedBy"), entry.get("runId")
    first_to = to_raw[0] if isinstance(to_raw, list) and to_raw and isinstance(to_raw[0], str) else ""
    repl = str(first_to) if first_to else (str(rb) if isinstance(rb, str) and rb else None)
    return RetiredTombstone(
        code=code,
        surface=surf,
        kind=str(entry.get("kind") or "fact"),
        summary=str(entry.get("title") or entry.get("summary") or ""),
        reason=str(entry.get("reason") or ""),
        retired_at=str(entry.get("date") or entry.get("retiredAt") or ""),
        replaced_by=repl,
        run_id=str(run_id) if isinstance(run_id, str) and run_id else None,
        leaf_key=str(entry.get("key") or code),
        op=str(entry.get("op") or "retire"),
    )


def _load_retired_map(codes_data: Mapping[str, object]) -> dict[str, RetiredTombstone]:
    raw = codes_data.get("retiredLeaves")
    return (
        {str(e["code"]): _parse_retired_entry(e) for e in raw if isinstance(e, dict) and e.get("code")}
        if isinstance(raw, list)
        else {}
    )


def _load_settled_runs(codes_data: Mapping[str, object]) -> dict[str, SettledRunRecord]:
    raw = codes_data.get("settledRuns")
    if not isinstance(raw, dict):
        return {}
    settled: dict[str, SettledRunRecord] = {}
    for rk, entry in raw.items():
        if isinstance(entry, dict) and str(rk):
            try:
                settled[str(rk)] = SettledRunRecord(
                    run_id=str(rk),
                    pr=int(entry["pr"]),
                    outcome=SettleOutcome(str(entry.get("outcome") or "merged")),
                    settled_at=str(entry.get("settledAt") or ""),
                )
            except (KeyError, TypeError, ValueError):
                pass
    return settled


def load_recorded_exceptions(codes_data: Mapping[str, object]) -> tuple[RecordedException, ...]:
    raw = codes_data.get("exceptions")
    if not isinstance(raw, list):
        return ()
    return tuple(
        RecordedException(
            run_id=str(e.get("runId") or ""),
            pr=p if isinstance((p := e.get("pr")), int) and not isinstance(p, bool) else 0,
            rule=str(e.get("rule") or ""),
            target=str(e.get("target") or ""),
            why=str(e.get("why") or ""),
            date=str(e.get("date") or ""),
        )
        for e in raw
        if isinstance(e, dict)
    )


def append_recorded_exceptions(register: FactsRegister, exceptions: Sequence[RecordedException]) -> None:
    if not exceptions:
        return
    raw = register.codes_meta.get("exceptions")
    items: list[dict[str, object]] = [dict(e) for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []
    items.extend(
        {"runId": e.run_id, "pr": e.pr, "rule": e.rule, "target": e.target, "why": e.why, "date": e.date}
        for e in exceptions
    )
    register.codes_meta["exceptions"] = items


def _load_repos_yml(facts_root: Path) -> tuple[dict[str, str], dict[str, str], str | None]:
    repos_raw = load_yaml_if_exists(facts_root / "repos.yml", limits.MAX_YAML_FILE_BYTES, label="repos.yml")
    if not isinstance(repos_raw, dict):
        return {}, {}, None
    repos, repo_slugs, code_ref_hash = {}, {}, None
    for k, v in repos_raw.items():
        ks = str(k)
        if ks == "codeReferencedHash":
            code_ref_hash = str(v) if isinstance(v, str) and v else None
        elif isinstance(v, dict):
            if isinstance(v.get("commit"), str):
                repos[ks] = str(v["commit"])
            if isinstance(v.get("repo"), str) and v["repo"]:
                repo_slugs[ks] = str(v["repo"])
        elif isinstance(v, str):
            repos[ks], repo_slugs[ks] = v, _default_repo_slug(ks)
    return repos, repo_slugs, code_ref_hash


def _infer_code_width(explicit_width: int | None, all_codes: list[str]) -> int:
    if explicit_width is not None:
        return explicit_width
    return max((len(m.group(4)) for c in all_codes if (m := CODE_RE.match(c)) and m.group(3) == "F"), default=6)


def _infer_prefix(
    codes_dict: Mapping[str, object], scope_cfg: ProductScopeConfig | None, all_codes: list[str], product: str
) -> str:
    if isinstance((tool_val := codes_dict.get("tool")), str) and tool_val:
        return tool_val
    if scope_cfg is not None and scope_cfg.prefix and scope_cfg.prefix != "FACT":
        return scope_cfg.prefix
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
        for rc in parsed[key] if isinstance(parsed.get(key), list) else ():
            if (f := register.facts.get(str(rc))) is not None and f.state == FactState.FRESH:
                register.facts[f.code] = replace(f, state=target, prev_state=FactState.FRESH)
    for key, target in (("stale_claims", ClaimState.STALE), ("contradicted_claims", ClaimState.CONTRADICTED)):
        for cid in parsed[key] if isinstance(parsed.get(key), list) else ():
            if (cl := register.claims.get(str(cid))) is not None and cl.state in (ClaimState.FRESH, ClaimState.STALE):
                register.claims[cl.claim_id] = replace(cl, state=target, prev_state=cl.state)


def _load_staged_runs_map(facts_root: Path, product: str) -> dict[str, object]:
    runs_dir = staged_runs_dir(facts_root, product)
    return (
        {s.run_id: s for f in sorted(runs_dir.glob("*.json")) if (s := load_staged_change(f))}
        if runs_dir.is_dir()
        else {}
    )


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
    repos, repo_slugs, code_ref_hash = _load_repos_yml(facts_root)
    load_codes = include_codes or (scope_cfg is None and codes_file.is_file())
    codes_raw = (
        load_yaml_if_exists(codes_file, limits.MAX_YAML_FILE_BYTES, label=codes_file.name) if load_codes else None
    )
    codes_dict: dict[str, object] = codes_raw if isinstance(codes_raw, dict) else {}
    live_raw, leaves_raw = codes_dict.get("live"), codes_dict.get("leaves")
    retired, settled_runs = (_load_retired_map(codes_dict), _load_settled_runs(codes_dict)) if load_codes else ({}, {})
    all_rows, rows_by_code = load_product_rows(shards_dir)
    facts: dict[str, Fact] = {code: fact_from_rows(code, rows) for code, rows in rows_by_code.items()}
    claims, claim_aliases, docsmap_meta, outline_refs = (
        load_claims_from_docsmap(facts_root, product, facts_root / "data" / f"{product}.docsmap.json")
        if include_claims
        else ({}, {}, {}, {})
    )
    cross_codes = {c for cl in claims.values() for c in cl.cross_codes}
    seams = load_seam_facts_for_codes(facts_root, product, cross_codes) if include_seams and cross_codes else {}
    known_codes = [*facts, *retired, *(tuple(str(k) for k in leaves_raw) if isinstance(leaves_raw, dict) else ())]
    prefix = _infer_prefix(codes_dict, scope_cfg, known_codes, product)
    register = FactsRegister(
        product=product,
        prefix=prefix,
        claim_prefix=prefix,
        code_width=_infer_code_width(explicit_width, known_codes),
        repos=repos,
        repo_slugs=repo_slugs,
        code_referenced_hash=code_ref_hash,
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
    repos_out: dict[str, object] = {
        rk: {"repo": repo_slug(rk, register.repo_slugs), "commit": sha} for rk, sha in register.repos.items()
    }
    if register.code_referenced_hash is not None or (
        isinstance(existing_raw, dict) and "codeReferencedHash" in existing_raw
    ):
        repos_out["codeReferencedHash"] = register.code_referenced_hash
    atomic_write_text(repos_file, yaml_dump(repos_out))


def _serialize_retired_tombstones(retired: Mapping[str, RetiredTombstone]) -> list[dict[str, object]]:
    return [
        {
            "code": t.code,
            "key": t.leaf_key or t.code,
            "title": t.summary,
            "op": t.op or "retire",
            "to": [t.replaced_by] if t.replaced_by is not None else [],
            "date": t.retired_at,
            "reason": t.reason,
            "surface": t.surface,
            "kind": t.kind,
            **({"runId": t.run_id} if t.run_id is not None else {}),
        }
        for code in sorted(retired)
        if (t := retired[code])
    ]


def _merge_codes_leaves(
    codes_out: Mapping[str, object], register: FactsRegister
) -> tuple[dict[str, object], dict[str, object]]:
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
    return leaves_dict, leaf_titles


def _save_codes_yml(facts_root: Path, register: FactsRegister) -> None:
    codes_file = facts_root / "data" / f"{register.product}.codes.yml"
    if not register.codes_loaded or not (
        register.codes_meta or codes_file.is_file() or register.retired or register.settled_runs
    ):
        return
    codes_out: dict[str, object] = copy.deepcopy(register.codes_meta) if register.codes_meta else {}
    codes_out.setdefault("version", 3)
    codes_out["tool"] = register.prefix
    surfaces = [str(s) for s in codes_out["surfaces"]] if isinstance(codes_out.get("surfaces"), list) else []
    surfaces.extend(
        dict.fromkeys(f.surface.upper() for f in register.facts.values() if f.surface.upper() not in surfaces)
    )
    codes_out["surfaces"] = surfaces
    for key in ("live", "titles", "slugs"):
        codes_out.setdefault(key, {})
    codes_out["leaves"], codes_out["leafTitles"] = _merge_codes_leaves(codes_out, register)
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
    codes_file = resolve_facts_root(facts_dir) / "data" / f"{product}.codes.yml"
    raw = load_yaml_if_exists(codes_file, limits.MAX_YAML_FILE_BYTES, label=codes_file.name)
    codes_out: dict[str, object] = dict(raw) if isinstance(raw, dict) else {}
    settled_map: dict[str, object] = (
        dict(codes_out["settledRuns"]) if isinstance(codes_out.get("settledRuns"), dict) else {}
    )
    settled_map[record.run_id] = {"pr": record.pr, "outcome": record.outcome.value, "settledAt": record.settled_at}
    codes_out["settledRuns"] = settled_map
    atomic_write_text(codes_file, yaml_dump(codes_out, allow_unicode=True))


def save_register(facts_dir: Path, register: FactsRegister) -> None:
    facts_root = resolve_facts_root(facts_dir)
    _save_codes_yml(facts_root, register)
    save_product_shards(facts_root / "facts" / register.product, register)
    save_docsmap_json(facts_root, register)
    runs_dir = staged_runs_dir(facts_root, register.product)
    if register.staged_runs:
        runs_dir.mkdir(parents=True, exist_ok=True)
        for run_id, staged in sorted(register.staged_runs.items()):
            if isinstance(staged, StagedFactsChange):
                dump_staged_change(staged, runs_dir / f"{run_id}.json")
    elif runs_dir.is_dir():
        for stale_run_file in runs_dir.glob("*.json"):
            stale_run_file.unlink()
    _save_repos_yml(facts_root, register)


def mint_fact_code(register: FactsRegister, surface: str, *, kind: str = "F", width: int | None = None) -> str:
    surf_up, kind_up = surface.strip().upper(), kind.strip().upper()
    if not surf_up or not kind_up:
        raise FactsValidationError("Surface and kind must be non-empty when minting a fact code.")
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
        is_unbound = not rem and cl.prose_ref is None
        if is_unbound:
            unbound.append(cid)
        ns = ClaimState.UNBOUND if is_unbound else (ClaimState.STALE if cl.state == ClaimState.FRESH else cl.state)
        register.claims[cid] = replace(cl, state=ns, codes=rem, prev_state=cl.state)
    return tombstone, tuple(unbound)
