from typing import Optional, Set, Tuple

from cumulusci.core.exceptions import (
    CumulusCIFailure,
    DependencyLookupError,
    GithubApiNotFoundError,
    TaskOptionsError,
)
from cumulusci.core.github import get_ref_for_tag, get_version_id_from_tag
from cumulusci.tasks.github.base import BaseGithubTask

MODES = ("warn", "block")
SKIP_HINT = 'To promote anyway: -o check_beta_org__skip "<reason>"'


class CheckBetaOrg(BaseGithubTask):
    task_docs = """
    Gate a production promotion on the weekly beta org result.

    Reads the commit status that weekly-orgs posts on the commit behind the
    beta being promoted: the one promote_package_version's version_id names,
    else the latest beta tag. Only a status posted by the weekly-orgs GitHub
    App counts, so a hand-posted or forged one can't unblock a promotion.
    Green continues. Red, untested, or a failed lookup warns or stops,
    depending on mode. Anything but green, and any skip reason, is returned
    as release_note for the release notes.
    """

    task_options = {
        "context": {
            "description": "Commit status to read. Default: weekly-orgs/beta-org",
        },
        "creator": {
            "description": "Login of the only account whose status counts. Default: weekly-orgs[bot]",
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
        self.options.setdefault("creator", "weekly-orgs[bot]")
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

        block = self.options["mode"] == "block"
        try:
            problem = self._check()
        except Exception as e:
            # In warn mode a GitHub or lookup error must not stop a release.
            if block:
                raise
            problem = f"Could not check the beta org result: {e}"

        if problem is None:
            return
        self.return_values["release_note"] = f"**Beta org check:** {problem}"
        if block:
            raise CumulusCIFailure(f"{problem}\n{SKIP_HINT}")
        self.logger.warning(
            f"{problem}\nThis will block promotion once the check switches to block mode."
        )

    def _check(self) -> Optional[str]:
        """Returns None when green, else what is wrong."""
        context = self.options["context"]
        repo = self.get_repo()
        version_id = self._promoted_version_id()
        if version_id:
            tag = self._beta_tag_for_version(repo, version_id)
            if tag is None:
                return f"No beta tag found for {version_id}, so its beta org result is unknown."
        else:
            tag = self.project_config.get_latest_tag(beta=True)

        sha = self._commit_for_tag(repo, tag)
        status, ignored = self._find_status(repo, sha, context)
        if status is not None and status.state == "success":
            self.logger.info(f"{tag}: {context} is green ({status.target_url})")
            return None
        if status is None:
            why = f"{context} is missing on {sha[:7]}"
            if ignored:
                why = (
                    f"no {context} from {self.options['creator']} on {sha[:7]}; "
                    f"ignored one from {', '.join(sorted(ignored))}"
                )
            return f"{tag} has not been tested by the weekly beta org yet ({why})."
        return f"{tag}: {context} is {status.state}. Report: {status.target_url}"

    def _promoted_version_id(self) -> Optional[str]:
        """The version_id promote_package_version will get, from flow config or -o."""
        if not self.flow:
            return None
        for step in self.flow.steps:
            if step.task_name == "promote_package_version":
                return step.task_config.get("options", {}).get("version_id")
        return None

    def _beta_tag_for_version(self, repo, version_id: str) -> Optional[str]:
        prefix = self.project_config.project__git__prefix_beta
        for release in repo.releases():
            if not release.tag_name.startswith(prefix):
                continue
            try:
                if get_version_id_from_tag(repo, release.tag_name) == version_id:
                    return release.tag_name
            except (GithubApiNotFoundError, DependencyLookupError):
                continue  # lightweight tag, or no 04t in its message; keep looking
        return None

    def _commit_for_tag(self, repo, tag_name: str) -> str:
        obj = get_ref_for_tag(repo, tag_name).object
        # Annotated tags point at a tag object, not the commit.
        if obj.type == "tag":
            return repo.tag(obj.sha).object.sha
        return obj.sha

    def _find_status(
        self, repo, sha: str, context: str
    ) -> Tuple[Optional[object], Set[str]]:
        """The newest status with this context from the trusted creator, and who else posted one.

        Reads the full status list, newest first: the combined status has no
        creator and keeps only the latest status per context, so a later
        status from anyone else would hide the App's.
        """
        ignored = set()
        for status in repo.commit(sha).statuses():
            if status.context != context:
                continue
            if status.creator.login == self.options["creator"]:
                return status, ignored
            ignored.add(status.creator.login)
        return None, ignored
