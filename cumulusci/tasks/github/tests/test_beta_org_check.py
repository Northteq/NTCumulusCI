from types import SimpleNamespace
from unittest import mock

import pytest

from cumulusci.core.config import TaskConfig
from cumulusci.core.exceptions import CumulusCIFailure, TaskOptionsError
from cumulusci.tasks.github.beta_org_check import CheckBetaOrg
from cumulusci.tests.util import create_project_config

REPORT = "https://github.com/Northteq/weekly-orgs/actions/runs/42"


def make_repo(statuses, ref_type="commit"):
    repo = mock.Mock()
    repo.ref.return_value = SimpleNamespace(
        object=SimpleNamespace(
            type=ref_type, sha="tagobj" if ref_type == "tag" else "abc1234"
        )
    )
    repo.tag.return_value = SimpleNamespace(object=SimpleNamespace(sha="abc1234"))
    repo.commit.return_value.status.return_value.statuses = [
        SimpleNamespace(context=c, state=s, target_url=REPORT) for c, s in statuses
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
    assert steps[2]["options"]["release_content"] == "^^check_beta_org.release_note"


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
