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


def make_task(repo, **options):
    project_config = create_project_config()
    project_config.get_latest_tag = mock.Mock(return_value="beta/1.2-Beta_3")
    task = CheckBetaOrg(project_config, TaskConfig({"options": options}))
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


def test_warn_mode_is_default_and_continues(caplog):
    task = make_task(make_repo([("weekly-orgs/beta-org", "failure")]))
    task()
    assert task.return_values == {"release_note": None}
    assert "will block promotion" in caplog.text and REPORT in caplog.text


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
