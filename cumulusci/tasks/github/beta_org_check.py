from typing import Optional

from cumulusci.core.exceptions import CumulusCIFailure, TaskOptionsError
from cumulusci.core.github import get_ref_for_tag
from cumulusci.tasks.github.base import BaseGithubTask

MODES = ("warn", "block")


class CheckBetaOrg(BaseGithubTask):
    task_docs = """
    Gate a production promotion on the weekly beta org result.

    Reads the commit status that weekly-orgs posts on the commit behind the
    latest beta tag, the same beta that promote_package_version picks when no
    version_id is given. Green continues. Red, or no status yet, warns or
    stops, depending on mode. Pass a skip reason to promote anyway; the reason
    is returned as release_note so the flow can add it to the release notes.
    """

    task_options = {
        "context": {
            "description": "Commit status to read. Default: weekly-orgs/beta-org",
        },
        "mode": {
            "description": "warn (log and continue) or block (stop the flow). Default: warn",
        },
        "skip": {
            "description": "Reason to promote without a green beta org run. Goes into the release notes.",
        },
    }

    def _init_options(self, kwargs):
        super()._init_options(kwargs)
        self.options.setdefault("context", "weekly-orgs/beta-org")
        self.options["mode"] = self.options.get("mode") or "warn"
        if self.options["mode"] not in MODES:
            raise TaskOptionsError(f"mode must be one of {', '.join(MODES)}")

    def _run_task(self):
        self.return_values = {"release_note": None}
        reason = (self.options.get("skip") or "").strip()
        if reason:
            self.logger.warning(f"Beta org check skipped: {reason}")
            self.return_values["release_note"] = f"**Beta org check skipped:** {reason}"
            return

        context = self.options["context"]
        repo = self.get_repo()
        tag = self.project_config.get_latest_tag(beta=True)
        sha = self._commit_for_tag(repo, tag)
        status = self._find_status(repo, sha, context)

        if status is not None and status.state == "success":
            self.logger.info(f"{tag}: {context} is green ({status.target_url})")
            return

        if status is None:
            problem = f"{tag} has not been tested by the weekly beta org yet ({context} is missing on {sha[:7]})."
        else:
            problem = f"{tag}: {context} is {status.state}. Report: {status.target_url}"
        hint = 'To promote anyway: -o check_beta_org__skip "<reason>"'

        if self.options["mode"] == "block":
            raise CumulusCIFailure(f"{problem}\n{hint}")
        self.logger.warning(
            f"{problem}\nThis will block promotion once the check switches to block mode."
        )

    def _commit_for_tag(self, repo, tag_name: str) -> str:
        obj = get_ref_for_tag(repo, tag_name).object
        # Annotated tags point at a tag object, not the commit.
        if obj.type == "tag":
            return repo.tag(obj.sha).object.sha
        return obj.sha

    def _find_status(self, repo, sha: str, context: str) -> Optional[object]:
        # The combined status holds only the latest status per context.
        for status in repo.commit(sha).status().statuses:
            if status.context == context:
                return status
        return None
