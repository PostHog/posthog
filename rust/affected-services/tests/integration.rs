use std::collections::HashSet;

use affected_services::affected::compute_affected;
use affected_services::graph::{build_old_package_graph, build_package_graph, find_repo_root};
use affected_services::images::{
    build_binary_to_crate_map, parse_images_yaml, ImageConfig, NON_CRATE_IMAGE_TRIGGERS,
};
use guppy::graph::PackageGraph;
use rstest::rstest;

fn load_test_fixtures() -> (PackageGraph, Vec<ImageConfig>) {
    let repo_root = find_repo_root().expect("must be in a git repo");
    let graph = build_package_graph(&repo_root.join("rust")).expect("cargo metadata");
    let images =
        parse_images_yaml(&repo_root.join(".github/rust-images.yml")).expect("images YAML");
    (graph, images)
}

// ── Structural tests ─────────────────────────────────────────────

#[test]
fn file_in_workspace_crate_affects_that_crate() {
    let (graph, images) = load_test_fixtures();
    let member = graph.workspace().iter().next().unwrap();
    let fake_path = format!(
        "rust/{}/src/lib.rs",
        member.source().workspace_path().unwrap()
    );
    let result = compute_affected(&[fake_path], None, &graph, &images).unwrap();
    assert!(!result.rebuild_all);
    assert!(
        result.crates.contains(&member.name().to_string()),
        "changing a file in {} should mark it affected",
        member.name()
    );
}

#[test]
fn directly_changed_is_subset_of_crates() {
    let (graph, images) = load_test_fixtures();
    let member = graph.workspace().iter().next().unwrap();
    let fake_path = format!(
        "rust/{}/src/lib.rs",
        member.source().workspace_path().unwrap()
    );
    let result = compute_affected(&[fake_path], None, &graph, &images).unwrap();
    let crates: HashSet<&str> = result.crates.iter().map(|s| s.as_str()).collect();
    for dc in &result.directly_changed {
        assert!(
            crates.contains(dc.as_str()),
            "directly_changed entry {dc} must appear in crates"
        );
    }
}

#[test]
fn rebuild_all_marks_every_workspace_crate() {
    let (graph, images) = load_test_fixtures();
    let result = compute_affected(&["rust/Cargo.lock".into()], None, &graph, &images).unwrap();
    assert!(result.rebuild_all);
    let workspace_count = graph.workspace().iter().count();
    assert_eq!(
        result.crates.len(),
        workspace_count,
        "rebuild_all should include all {} workspace crates",
        workspace_count
    );
}

#[test]
fn file_outside_workspace_produces_no_crates() {
    let (graph, images) = load_test_fixtures();
    for file in ["README.md", "rust/AGENTS.md"] {
        let result = compute_affected(&[file.into()], None, &graph, &images).unwrap();
        assert!(!result.rebuild_all, "{file} must not mark every crate");
        assert!(result.crates.is_empty());
        assert!(result.images.is_empty());
    }
}

#[test]
fn multi_file_is_union() {
    let (graph, images) = load_test_fixtures();
    let members: Vec<_> = graph.workspace().iter().collect();
    let (a, b) = (&members[0], &members[1]);
    let path_a = format!("rust/{}/src/lib.rs", a.source().workspace_path().unwrap());
    let path_b = format!("rust/{}/src/lib.rs", b.source().workspace_path().unwrap());

    let result_a = compute_affected(std::slice::from_ref(&path_a), None, &graph, &images).unwrap();
    let result_b = compute_affected(std::slice::from_ref(&path_b), None, &graph, &images).unwrap();
    let result_both = compute_affected(&[path_a, path_b], None, &graph, &images).unwrap();

    let union: HashSet<&str> = result_a
        .crates
        .iter()
        .chain(&result_b.crates)
        .map(|s| s.as_str())
        .collect();
    let combined: HashSet<&str> = result_both.crates.iter().map(|s| s.as_str()).collect();
    assert_eq!(
        union, combined,
        "multi-file result should be the union of individual results"
    );
}

// ── Completeness tests ──────────────────────────────────────────

#[test]
fn every_deployable_binary_has_an_image_entry() {
    let non_deployable: HashSet<&str> = [
        "affected-services",
        "debug_rule",
        "stl_dump",
        "run", // hogvm dev/diff CLI, not a service
        "hermes",
        "logs-ingestion-bench",   // logs consumer benchmark CLI, not a service
        "personhog-stateright",   // model-checker explorer CLI, not a service
        "personhog-test-harness", // e2e load/correctness harness CLI, not a service
        "reconcile_dispatch",     // operator-invoked cohort reconcile dispatcher CLI, not a service
        // Not deployed yet; the deploy PR adds its image to rust-images.yml
        // with its Depot project and ECR repos, and removes this entry.
        "connector-gateway-router",
    ]
    .into();

    let (graph, images) = load_test_fixtures();
    let bin_to_crate = build_binary_to_crate_map(&graph);

    let image_binaries: HashSet<&str> = images
        .iter()
        .map(|img| img.bin.as_deref().unwrap_or(&img.image))
        .collect();

    let mut missing = Vec::new();
    for bin_name in bin_to_crate.keys() {
        if non_deployable.contains(bin_name.as_str()) {
            continue;
        }
        if !image_binaries.contains(bin_name.as_str()) {
            missing.push(bin_name.as_str());
        }
    }
    missing.sort();
    assert!(
        missing.is_empty(),
        "workspace binaries missing from .github/rust-images.yml: {:?}\n\
         If these are not deployable services, add them to `non_deployable` in this test.",
        missing,
    );
}

// These compile only protos vendored in their own crate, so `../proto/**`
// cannot change them. Each is named, so any other script stays under the check.
const VENDORED_PROTO_BUILD_SCRIPTS: &[&str] = &["rust/connector-gateway-router/build.rs"];

fn needs_proto_rule(relative_path: &str, build_rs: &str) -> bool {
    if VENDORED_PROTO_BUILD_SCRIPTS.contains(&relative_path) {
        return false;
    }
    build_rs.contains("tonic_build")
        || build_rs.contains("prost_build")
        || build_rs.contains("protobuf_codegen")
}

#[test]
fn only_named_vendored_proto_build_scripts_skip_the_proto_rule() {
    let vendored =
        r#"tonic_build::configure().compile_protos(&["protos/Flight.proto"], &["protos"])?;"#;
    let shared = r#"let root = std::env::var("PROTO_ROOT")?; tonic_build::compile_protos(format!("{root}/x.proto"))?;"#;
    let cases: &[(&str, &str, bool)] = &[
        ("rust/connector-gateway-router/build.rs", vendored, false),
        // The same vendored layout in any other crate still needs the rule.
        ("rust/other-crate/build.rs", vendored, true),
        ("rust/other-crate/build.rs", shared, true),
        (
            "rust/other-crate/build.rs",
            r#"prost_build::compile_protos(&["a.proto"], &["."])?;"#,
            true,
        ),
        (
            "rust/other-crate/build.rs",
            r#"protobuf_codegen::Codegen::new().run()?;"#,
            true,
        ),
        (
            "rust/other-crate/build.rs",
            r#"println!("cargo:rerun-if-changed=build.rs");"#,
            false,
        ),
        // The name must match the whole path, not a suffix.
        ("rust/x/connector-gateway-router/build.rs", vendored, true),
    ];
    for (path, content, expected) in cases {
        assert_eq!(
            needs_proto_rule(path, content),
            *expected,
            "{path}: {content}"
        );
    }
}

#[test]
fn proto_build_scripts_are_in_determinator_rules() {
    let repo_root = find_repo_root().expect("must be in a git repo");
    let workspace_dir = repo_root.join("rust");

    let rules_content =
        std::fs::read_to_string(workspace_dir.join("affected-services/determinator-rules.toml"))
            .expect("determinator-rules.toml");

    let mut proto_rule_crates: HashSet<String> = HashSet::new();
    let mut in_proto_rule = false;
    let mut in_mark_changed = false;
    for line in rules_content.lines() {
        let trimmed = line.trim();
        if trimmed == "[[path-rule]]" {
            in_proto_rule = false;
            in_mark_changed = false;
        }
        if trimmed.contains("../proto/**") {
            in_proto_rule = true;
        }
        if in_proto_rule && trimmed.starts_with("mark-changed") {
            in_mark_changed = true;
        }
        if in_mark_changed {
            for part in trimmed.split('"') {
                let part = part.trim();
                if !part.is_empty()
                    && !part.contains("mark-changed")
                    && !part.contains('[')
                    && !part.contains(']')
                    && !part.contains(',')
                    && !part.contains('=')
                {
                    proto_rule_crates.insert(part.to_string());
                }
            }
            if trimmed.contains(']') {
                in_mark_changed = false;
            }
        }
    }

    let graph = build_package_graph(&workspace_dir).expect("cargo metadata");

    let mut missing = Vec::new();
    for member in graph.workspace().iter() {
        let crate_dir = workspace_dir.join(
            member
                .source()
                .workspace_path()
                .expect("workspace member has path"),
        );
        let build_rs = crate_dir.join("build.rs");
        if !build_rs.exists() {
            continue;
        }
        let content = std::fs::read_to_string(&build_rs).unwrap_or_default();
        let relative = build_rs
            .strip_prefix(&repo_root)
            .expect("build script is inside the repo")
            .to_string_lossy()
            .replace('\\', "/");
        if needs_proto_rule(&relative, &content) && !proto_rule_crates.contains(member.name()) {
            missing.push(member.name().to_string());
        }
    }
    missing.sort();
    assert!(
        missing.is_empty(),
        "crates with proto build scripts missing from determinator-rules.toml proto rule: {:?}\n\
         Add these to the `mark-changed` list for the `../proto/**` path-rule.",
        missing,
    );
}

// ── Concrete tests ───────────────────────────────────────────────
//
// Update these when adding/removing/renaming services.

#[test]
fn every_image_resolves_to_a_workspace_binary() {
    let (graph, images) = load_test_fixtures();
    let bin_to_crate = build_binary_to_crate_map(&graph);
    for img in &images {
        let bin_name = img.bin.as_deref().unwrap_or(&img.image);
        if NON_CRATE_IMAGE_TRIGGERS
            .iter()
            .any(|&(name, _)| name == img.image)
        {
            continue;
        }
        assert!(
            bin_to_crate.contains_key(bin_name),
            "image '{}' references binary '{}' which doesn't exist in the workspace",
            img.image,
            bin_name,
        );
    }
}

#[test]
fn leaf_service_only_affects_itself_and_dependents() {
    let (graph, images) = load_test_fixtures();
    let result =
        compute_affected(&["rust/capture/src/main.rs".into()], None, &graph, &images).unwrap();
    assert!(!result.rebuild_all);
    assert_eq!(result.directly_changed, vec!["capture"]);
    assert_eq!(
        result.images,
        vec![
            "capture",
            "capture-apm-metrics",
            "capture-logs",
            "replay-recorder-v4"
        ]
    );
}

#[test]
fn proto_change_maps_to_proto_crates() {
    let (graph, images) = load_test_fixtures();
    let result =
        compute_affected(&["proto/personhog.proto".into()], None, &graph, &images).unwrap();
    assert!(!result.rebuild_all);
    assert!(result.directly_changed.contains(&"personhog-proto".into()));
    assert!(result
        .directly_changed
        .contains(&"kafka-assigner-proto".into()));
    assert!(
        result.images.len() > 2,
        "proto change should propagate to multiple images"
    );
}

#[test]
fn migration_only_triggers_sqlx_migrate() {
    let (graph, images) = load_test_fixtures();
    let result = compute_affected(
        &["rust/persons_migrations/new.sql".into()],
        None,
        &graph,
        &images,
    )
    .unwrap();
    assert!(!result.rebuild_all);
    assert_eq!(result.images, vec!["sqlx-migrate"]);
    assert!(result.crates.is_empty());
}

#[test]
fn multi_binary_crate_produces_all_images() {
    let (graph, images) = load_test_fixtures();
    let result = compute_affected(
        &["rust/feature-flags/src/lib.rs".into()],
        None,
        &graph,
        &images,
    )
    .unwrap();
    assert!(!result.rebuild_all);
    assert!(result.images.contains(&"feature-flags".into()));
    assert!(result.images.contains(&"flags-cache-warmer".into()));
}

// ── Path-rule ordering tests ─────────────────────────────────────

#[rstest]
#[case::hypercache_rule_fires_before_catch_all(
    "posthog/api/feature_flag.py",
    false,
    &["feature-flags", "hypercache-server", "common-hypercache"],
)]
#[case::cohorts_migration_rule_fires_before_catch_all(
    "products/cohorts/backend/migrations/0024_example.py",
    false,
    &["common-cohort-team-access", "cohort-core"],
)]
#[case::cymbal_fixture_rule_fires_before_catch_all(
    "products/error_tracking/backend/tests/fixtures/issue_change_data.json",
    false,
    &["cymbal"],
)]
#[case::catch_all_ignores_unrelated_non_rust_files(
    "frontend/src/foo.tsx",
    false,
    &[],
)]
#[case::ci_harness_change_triggers_rebuild_all(
    ".github/workflows/ci-rust.yml",
    true,
    &[],
)]
fn path_rule_ordering(
    #[case] file: &str,
    #[case] expect_rebuild_all: bool,
    #[case] expect_crates: &[&str],
) {
    let (graph, images) = load_test_fixtures();
    let result = compute_affected(&[file.into()], None, &graph, &images).unwrap();
    assert_eq!(
        result.rebuild_all, expect_rebuild_all,
        "rebuild_all mismatch for {file}"
    );
    if !expect_rebuild_all {
        let crates: HashSet<&str> = result.crates.iter().map(|s| s.as_str()).collect();
        if expect_crates.is_empty() {
            assert!(
                crates.is_empty(),
                "expected no crates for {file}, got {crates:?}"
            );
        } else {
            for name in expect_crates {
                assert!(crates.contains(name), "{file} should mark {name} affected");
            }
        }
    }
}

// ── Determinator two-graph tests ─────────────────────────────────

#[test]
fn same_old_and_new_graph_matches_none_fallback() {
    let (graph, images) = load_test_fixtures();
    let changed = vec!["rust/capture/src/main.rs".into()];

    let result_none = compute_affected(&changed, None, &graph, &images).unwrap();
    let result_some = compute_affected(&changed, Some(&graph), &graph, &images).unwrap();

    assert_eq!(result_none.crates, result_some.crates);
    assert_eq!(result_none.images, result_some.images);
    assert_eq!(result_none.rebuild_all, result_some.rebuild_all);
    assert_eq!(result_none.directly_changed, result_some.directly_changed);
}

#[test]
fn old_graph_no_changed_files_produces_empty() {
    let (graph, images) = load_test_fixtures();
    let result = compute_affected(&[], Some(&graph), &graph, &images).unwrap();
    assert!(!result.rebuild_all);
    assert!(result.crates.is_empty());
    assert!(result.images.is_empty());
}

#[test]
fn two_graph_lockfile_alone_does_not_rebuild_all() {
    let (graph, images) = load_test_fixtures();
    let result =
        compute_affected(&["rust/Cargo.lock".into()], Some(&graph), &graph, &images).unwrap();
    assert!(
        !result.rebuild_all,
        "a lockfile change with an old graph to diff against must not force rebuild-all — the determinator's summary diff decides what is affected"
    );
    assert!(result.crates.is_empty());
    assert!(result.images.is_empty());
}

#[test]
fn single_graph_lockfile_triggers_rebuild_all() {
    let (graph, images) = load_test_fixtures();
    let result = compute_affected(&["rust/Cargo.lock".into()], None, &graph, &images).unwrap();
    assert!(
        result.rebuild_all,
        "Cargo.lock change without old graph should force rebuild-all"
    );
    let workspace_count = graph.workspace().iter().count();
    assert_eq!(result.crates.len(), workspace_count);
}

#[test]
fn old_graph_leaf_service() {
    let (graph, images) = load_test_fixtures();
    let result = compute_affected(
        &["rust/capture/src/main.rs".into()],
        Some(&graph),
        &graph,
        &images,
    )
    .unwrap();
    assert!(!result.rebuild_all);
    assert_eq!(result.directly_changed, vec!["capture"]);
    assert!(result.crates.contains(&"capture".into()));
}

#[test]
fn old_graph_proto_propagation() {
    let (graph, images) = load_test_fixtures();
    let result = compute_affected(
        &["proto/personhog.proto".into()],
        Some(&graph),
        &graph,
        &images,
    )
    .unwrap();
    assert!(!result.rebuild_all);
    assert!(result.directly_changed.contains(&"personhog-proto".into()));
    assert!(
        result.images.len() > 2,
        "proto change should propagate to multiple images via old_graph path"
    );
}

#[test]
fn old_graph_from_master() {
    let repo_root = find_repo_root().expect("must be in a git repo");
    let old_graph = match build_old_package_graph("master", "rust") {
        Some(g) => g,
        None => {
            eprintln!("skipping: could not build old graph from master");
            return;
        }
    };
    let new_graph = build_package_graph(&repo_root.join("rust")).expect("cargo metadata");
    let images =
        parse_images_yaml(&repo_root.join(".github/rust-images.yml")).expect("images YAML");

    let result = compute_affected(
        &["rust/capture/src/main.rs".into()],
        Some(&old_graph),
        &new_graph,
        &images,
    )
    .unwrap();
    assert!(result.crates.contains(&"capture".into()));
}
