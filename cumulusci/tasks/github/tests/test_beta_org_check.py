from types import SimpleNamespace
from unittest import mock

import pytest

from cumulusci.core.config import TaskConfig
from cumulusci.core.exceptions import (
    CumulusCIFailure,
    DependencyLookupError,
    GithubApiNotFoundError,
    TaskOptionsError,
)
from cumulusci.tasks.github.beta_org_check import CheckBetaOrg
from cumulusci.tests.util import create_project_config

REPORT = "https://github.com/Northteq/weekly-orgs/actions/runs/42"
APP = "weekly-orgs[bot]"


def make_repo(statuses, ref_type="commit"):
    repo = mock.Mock()
    repo.ref.return_value = SimpleNamespace(
        object=SimpleNamespace(
            type=ref_type, sha="tagobj" if ref_type == "tag" else "abc1234"
        )
    )
    repo.tag.return_value = SimpleNamespace(object=SimpleNamespace(sha="abc1234"))
    # newest first, as GET /commits/{sha}/statuses returns them; (context, state[, creator])
    repo.commit.return_value.statuses.return_value = [
        SimpleNamespace(
            context=st[0],
            state=st[1],
            target_url=REPORT,
            creator=SimpleNamespace(login=st[2] if len(st) > 2 else APP),
        )
        for st in statuses
    ]
    return repo


def make_task(repo, flow=None, **options):
    project_config = create_project_config()
    project_config.get_latest_tag = mock.Mock(return_value="beta/1.2-Beta_3")
    task = CheckBetaOrg(project_config, TaskConfig({"options": options}), flow=flow)
    task._init_task = mock.Mock()  # skips the GitHub service login
    task.get_repo = mock.Mock(return_value=repo)
    return task


def test_green_continues(caplog):
    caplog.set_level("INFO")
    repo = make_repo([("weekly-orgs/beta-org", "success")])
    task = make_task(repo, mode="block")
    task()
    assert task.return_values == {"release_note": None}
    repo.commit.assert_called_once_with("abc1234")
    assert "is green" in caplog.text


@pytest.mark.parametrize("state", ["failure", "error", "pending"])
def test_red_blocks_with_report_link(state):
    task = make_task(make_repo([("weekly-orgs/beta-org", state)]), mode="block")
    with pytest.raises(CumulusCIFailure, match=REPORT) as e:
        task()
    assert "check_beta_org__skip" in str(e.value)


def test_untested_blocks():
    task = make_task(make_repo([("other", "success")]), mode="block")
    with pytest.raises(CumulusCIFailure, match="has not been tested"):
        task()


def test_warn_mode_is_default_and_records_release_note(caplog):
    task = make_task(make_repo([("weekly-orgs/beta-org", "failure")]))
    task()
    note = task.return_values["release_note"]
    assert note.startswith("**Beta org check:**") and REPORT in note
    assert "will block promotion" in caplog.text and REPORT in caplog.text


def test_lookup_error_warns_in_warn_mode():
    repo = make_repo([])
    repo.commit.side_effect = RuntimeError("403 Resource not accessible")
    task = make_task(repo)
    task()
    assert "Could not check" in task.return_values["release_note"]


def test_lookup_error_raises_in_block_mode():
    repo = make_repo([])
    repo.commit.side_effect = RuntimeError("403 Resource not accessible")
    with pytest.raises(RuntimeError):
        make_task(repo, mode="block")()


def promote_flow(version_id):
    step = SimpleNamespace(
        task_name="promote_package_version",
        task_config={"options": {"version_id": version_id}},
    )
    return SimpleNamespace(steps=[step], logger=mock.Mock())


def with_beta_releases(repo, tags):
    repo.releases.return_value = [SimpleNamespace(tag_name=t) for t in tags]


@mock.patch(
    "cumulusci.tasks.github.beta_org_check.get_version_id_from_tag",
    lambda repo, tag: {"beta/1.1-Beta_1": "04tOLD", "beta/1.2-Beta_3": "04tNEW"}[tag],
)
def test_explicit_version_id_checks_its_own_tag():
    repo = make_repo([("weekly-orgs/beta-org", "failure")])
    with_beta_releases(repo, ["release/1.0", "beta/1.2-Beta_3", "beta/1.1-Beta_1"])
    task = make_task(repo, flow=promote_flow("04tOLD"), mode="block")
    with pytest.raises(CumulusCIFailure, match="beta/1.1-Beta_1"):
        task()
    task.project_config.get_latest_tag.assert_not_called()
    repo.ref.assert_called_once_with("tags/beta/1.1-Beta_1")


@mock.patch(
    "cumulusci.tasks.github.beta_org_check.get_version_id_from_tag",
    lambda repo, tag: "04tOTHER",
)
def test_explicit_version_id_without_tag_is_unknown():
    repo = make_repo([("weekly-orgs/beta-org", "success")])
    with_beta_releases(repo, ["beta/1.2-Beta_3"])
    task = make_task(repo, flow=promote_flow("04tOLD"), mode="block")
    with pytest.raises(CumulusCIFailure, match="No beta tag found for 04tOLD"):
        task()


def test_annotated_tag_resolves_to_commit():
    repo = make_repo([("weekly-orgs/beta-org", "success")], ref_type="tag")
    make_task(repo, mode="block")()
    repo.tag.assert_called_once_with("tagobj")
    repo.commit.assert_called_once_with("abc1234")


def test_skip_returns_release_note_without_reading_status():
    repo = make_repo([("weekly-orgs/beta-org", "failure")])
    task = make_task(repo, mode="block", skip="hotfix for client outage")
    task()
    assert task.return_values == {
        "release_note": "**Beta org check skipped:** hotfix for client outage"
    }
    repo.ref.assert_not_called()


def test_bad_mode():
    with pytest.raises(TaskOptionsError):
        make_task(make_repo([]), mode="loud")


def test_flow_runs_check_first_and_passes_note_to_release():
    flow = create_project_config().flows__release_2gp_production
    steps = flow["steps"]
    assert min(steps) == 0.5 and steps[0.5]["task"] == "check_beta_org"
    assert steps[2]["options"]["release_content"] == "^^?check_beta_org.release_note"


def test_reads_version_id_from_real_flow_runtime_options():
    from cumulusci.core.config import FlowConfig
    from cumulusci.core.flowrunner import FlowCoordinator

    project_config = create_project_config()
    flow = FlowCoordinator(
        project_config,
        FlowConfig(project_config.flows__release_2gp_production),
        options={"promote_package_version": {"version_id": "04tFROM_CLI"}},
    )
    task = CheckBetaOrg(project_config, TaskConfig({"options": {}}), flow=flow)
    assert task._promoted_version_id() == "04tFROM_CLI"


# ---------------------------------------------------------------- creator check


def test_success_from_another_creator_counts_as_untested():
    repo = make_repo([("weekly-orgs/beta-org", "success", "mallory")])
    task = make_task(repo, mode="block")
    with pytest.raises(CumulusCIFailure, match="ignored one from mallory"):
        task()


def test_later_status_from_another_creator_does_not_hide_the_apps():
    statuses = [
        ("weekly-orgs/beta-org", "failure", "mallory"),  # newest
        ("weekly-orgs/beta-org", "success", APP),
    ]
    make_task(make_repo(statuses), mode="block")()  # green: the App's result counts

    statuses = [
        ("weekly-orgs/beta-org", "success", "mallory"),  # newest
        ("weekly-orgs/beta-org", "failure", APP),
    ]
    with pytest.raises(CumulusCIFailure, match="is failure"):
        make_task(make_repo(statuses), mode="block")()


def test_creator_option_overrides_the_app():
    repo = make_repo([("weekly-orgs/beta-org", "success", "other-app[bot]")])
    make_task(repo, mode="block", creator="other-app[bot]")()


# ---------------------------------------------------------------- tag scan errors


@pytest.mark.parametrize(
    "error", [GithubApiNotFoundError("lightweight"), DependencyLookupError("no 04t")]
)
def test_expected_tag_errors_keep_scanning(error):
    def version_id(repo, tag):
        if tag == "beta/1.2-Beta_3":
            raise error
        return "04tOLD"

    repo = make_repo([("weekly-orgs/beta-org", "success")])
    with_beta_releases(repo, ["beta/1.2-Beta_3", "beta/1.1-Beta_1"])
    with mock.patch(
        "cumulusci.tasks.github.beta_org_check.get_version_id_from_tag", version_id
    ):
        make_task(repo, flow=promote_flow("04tOLD"), mode="block")()
    repo.ref.assert_called_once_with("tags/beta/1.1-Beta_1")


def test_other_tag_errors_are_not_reported_as_no_beta_tag():
    repo = make_repo([("weekly-orgs/beta-org", "success")])
    with_beta_releases(repo, ["beta/1.2-Beta_3", "beta/1.1-Beta_1"])
    with mock.patch(
        "cumulusci.tasks.github.beta_org_check.get_version_id_from_tag",
        side_effect=RuntimeError("403 rate limit exceeded"),
    ):
        with pytest.raises(RuntimeError, match="rate limit"):
            make_task(repo, flow=promote_flow("04tOLD"), mode="block")()
        task = make_task(repo, flow=promote_flow("04tOLD"))
        task()
    note = task.return_values["release_note"]
    assert "Could not check" in note and "No beta tag found" not in note


# ---------------------------------------------------------------- skipped check


@pytest.mark.parametrize(
    "skip,override",
    [(["check_beta_org"], {}), ([], {0.5: {"task": "None"}})],
    ids=["--skip", "task: None"],
)
def test_release_still_resolves_its_options_when_the_check_is_skipped(skip, override):
    from cumulusci.core.config import FlowConfig
    from cumulusci.core.flowrunner import FlowCoordinator

    project_config = create_project_config()
    config = dict(project_config.flows__release_2gp_production)
    config["steps"] = {**config["steps"], **override}
    flow = FlowCoordinator(project_config, FlowConfig(config), skip=skip)
    assert flow.steps[0].skip  # step 0.5, the check
    release = next(s for s in flow.steps if s.task_name == "github_release")
    options = {"release_content": release.task_config["options"]["release_content"]}
    flow.resolve_return_value_options(options)  # was NameError: Path not found
    assert options == {"release_content": None}
