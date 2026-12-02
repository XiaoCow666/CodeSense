from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_root_wrapper_uses_only_root_owned_runtime_for_release_steps():
    wrapper = (REPO_ROOT / "ops" / "codesense-github-deploy.sh").read_text(
        encoding="utf-8"
    )
    runtime = (REPO_ROOT / "ops" / "codesense-deploy-runtime.sh").read_text(
        encoding="utf-8"
    )

    assert '[[ "$EUID" -eq 0 ]]' in wrapper
    assert 'source "$runtime_lib"' in wrapper
    assert "codesense_deploy_runtime" in wrapper
    assert '"$runuser_bin" -u "$deploy_user"' in runtime
    assert '"$runuser_bin" -u "$app_user"' in runtime
    assert '"$systemctl_bin" restart codesense' in runtime
    assert '"$curl_bin" --fail' in runtime
    assert "/usr/sbin/runuser -u \"$app_user\"" not in wrapper


def test_deploy_uid_smoke_test_runs_the_shared_runtime_as_root():
    workflow = (REPO_ROOT / ".github" / "workflows" / "test-codesense.yml").read_text(
        encoding="utf-8"
    )
    smoke_test = REPO_ROOT / "ops" / "codesense-deployment-uid-smoke-test.sh"

    assert smoke_test.exists()
    assert "sudo -n bash ops/codesense-deployment-uid-smoke-test.sh" in workflow


def test_wrapper_avoids_readonly_local_collision_and_sets_app_cwd():
    wrapper = (REPO_ROOT / "ops" / "codesense-github-deploy.sh").read_text(
        encoding="utf-8"
    )

    for colliding_name in ("app_dir", "deploy_user", "app_user", "runtime_python"):
        assert f"readonly {colliding_name}=" not in wrapper

    assert 'cd "$cfg_app_dir"' in wrapper


def test_auto_review_and_deploy_workflow_enforces_trusted_collaborators():
    workflow = (
        REPO_ROOT / ".github" / "workflows" / "auto-review-and-deploy.yml"
    ).read_text(encoding="utf-8")
    codeowners = (REPO_ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")

    assert 'workflows: ["Test CodeSense"]' in workflow
    assert 'AUTO_PASS_COLLABORATORS = new Set(["ggboyxkw666", "Swan1127"])' in workflow
    assert 'OWNER_LOGIN = "XiaoCow666"' in workflow
    assert "getCollaboratorPermissionLevel" in workflow
    assert "AUTO_MERGE_REQUIRE_OWNER_APPROVAL" in workflow
    assert "/approve-merge" in workflow
    assert "isHighRiskPath" in workflow
    assert "group: codesense-production" in workflow
    assert "name: production" in workflow

    for protected_path in (
        "/.github/ @XiaoCow666",
        "/ops/ @XiaoCow666",
        "/database_maintenance.py @XiaoCow666",
        "/requirements.txt @XiaoCow666",
    ):
        assert protected_path in codeowners


def test_readonly_inspector_workflow_uses_isolated_environment_and_allowlist():
    workflow = (
        REPO_ROOT / ".github" / "workflows" / "inspect-production-readonly.yml"
    ).read_text(encoding="utf-8")

    assert "workflow_dispatch:" in workflow
    assert "permissions: {}" in workflow
    assert "name: production-readonly" in workflow
    assert '[[ "$ECS_SSH_USER" == "codesense-readonly" ]]' in workflow
    assert '["XiaoCow666","ggboyxkw666","Swan1127"]' in workflow
    assert "ECS_READONLY_SSH_PRIVATE_KEY" in workflow
