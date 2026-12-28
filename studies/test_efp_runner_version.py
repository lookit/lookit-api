"""Tests for deprecating old Ember Frame Player experiment runner versions.

Covers the shared helpers in studies/helpers.py and the Study methods that use them.
Form-level tests live in exp/tests/test_runner_forms.py and the build gate is covered
in exp/tests/test_study_views.py.
"""

from datetime import timedelta
from http import HTTPStatus
from unittest.mock import Mock, patch

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings
from parameterized import parameterized

from accounting.tests import CUTOVER_TO_COME
from studies.experiment_builder import get_branch_sha
from studies.helpers import (
    EFP_LATEST_VERSION_NOT_ON_GITHUB,
    EFP_LATEST_VERSION_UNRESOLVABLE,
    EFP_MINIMUM_COMMIT_DATE,
    EFP_VERSION_UNVERIFIABLE,
    efp_runner_version_error,
    get_branch_head_sha,
    get_commit_datetime,
    get_repo_path,
    github_api_get,
    is_default_player_repo,
)
from studies.models import Lab, Study, StudyType

DEFAULT_REPO = "https://github.com/lookit/ember-lookit-frameplayer"
CUSTOM_REPO = "https://github.com/someone/ember-lookit-frameplayer"
NON_GITHUB_REPO = "https://gitlab.com/someone/ember-lookit-frameplayer"

# Derived from the cutoff so these stay valid whenever the cutoff moves.
DEPRECATED_COMMIT_DATE = EFP_MINIMUM_COMMIT_DATE - timedelta(days=1)
SUPPORTED_COMMIT_DATE = EFP_MINIMUM_COMMIT_DATE + timedelta(days=1)

DEPRECATED_SHA = "0" * 40
SUPPORTED_SHA = "1" * 40
HEAD_SHA = "2" * 40


def mock_commit_response(commit_date):
    """A GitHub commits API response pinning a commit to this committer date."""
    return Mock(
        ok=True,
        status_code=HTTPStatus.OK,
        json=Mock(
            return_value={"commit": {"committer": {"date": commit_date.isoformat()}}}
        ),
    )


def mock_rate_limited_response():
    """A GitHub 429, with the error message and headers GitHub sends with one."""
    return Mock(
        ok=False,
        status_code=HTTPStatus.TOO_MANY_REQUESTS,
        json=Mock(
            return_value={"message": "You have exceeded a secondary rate limit."}
        ),
        headers={
            "x-ratelimit-limit": "60",
            "x-ratelimit-remaining": "58",
            "x-ratelimit-reset": "1796253154",
            "retry-after": "60",
            "x-github-request-id": "ABCD:1234",
        },
    )


def mock_branch_response():
    """A GitHub refs API response for a branch pointing at HEAD_SHA."""
    return Mock(
        ok=True,
        status_code=HTTPStatus.OK,
        json=Mock(return_value={"object": {"sha": HEAD_SHA}}),
    )


def mock_bad_credentials_response():
    """GitHub's 401 for an expired, revoked or mistyped token."""
    return Mock(
        ok=False,
        status_code=HTTPStatus.UNAUTHORIZED,
        json=Mock(return_value={"message": "Bad credentials"}),
        headers={"x-github-request-id": "ABCD:5678"},
    )


@override_settings(EMBER_EXP_PLAYER_REPO=DEFAULT_REPO)
class GetRepoPathTestCase(TestCase):
    @parameterized.expand(
        [
            ("plain", DEFAULT_REPO),
            ("trailing slash", f"{DEFAULT_REPO}/"),
            ("dot git", f"{DEFAULT_REPO}.git"),
            ("www", "https://www.github.com/lookit/ember-lookit-frameplayer"),
            ("http", "http://github.com/lookit/ember-lookit-frameplayer"),
            ("mixed case host", "https://GitHub.com/lookit/ember-lookit-frameplayer"),
            ("surrounding whitespace", f"  {DEFAULT_REPO}  "),
        ]
    )
    def test_extracts_owner_and_repo(self, _name, url):
        """All URL variations that are parameterized above resolve to the same owner and repo"""
        self.assertEqual(get_repo_path(url), "lookit/ember-lookit-frameplayer")

    @parameterized.expand(
        [
            ("non github host", NON_GITHUB_REPO),
            ("no host", "lookit/ember-lookit-frameplayer"),
            ("github with no path", "https://github.com/"),
            ("empty", ""),
            ("none", None),
        ]
    )
    def test_returns_none_when_not_a_github_repo_url(self, _name, url):
        """Returns None rather than raising, so callers can fall back."""
        self.assertIsNone(get_repo_path(url))


@override_settings(EMBER_EXP_PLAYER_REPO=DEFAULT_REPO)
class IsDefaultPlayerRepoTestCase(TestCase):
    @parameterized.expand(
        [
            ("plain", DEFAULT_REPO),
            ("trailing slash", f"{DEFAULT_REPO}/"),
            ("dot git", f"{DEFAULT_REPO}.git"),
            ("dot git and trailing slash", f"{DEFAULT_REPO}.git/"),
            ("www", "https://www.github.com/lookit/ember-lookit-frameplayer"),
            ("http", "http://github.com/lookit/ember-lookit-frameplayer"),
            ("mixed case", "HTTP://www.GitHub.com/lookit/Ember-Lookit-Frameplayer"),
        ]
    )
    def test_recognizes_default_repo(self, _name, url):
        """All URL variations that are parameterized above resolve to the default EFP repository"""
        self.assertTrue(is_default_player_repo(url))

    @parameterized.expand(
        [
            ("different owner of same repo (fork)", CUSTOM_REPO),
            ("same owner, different repo", "https://github.com/lookit/lookit-api"),
            ("same path, different host", NON_GITHUB_REPO),
            ("empty", ""),
            ("none", None),
        ]
    )
    def test_rejects_other_repos(self, _name, url):
        """
        All URL variations that are parameterized above are correctly identified
        as not being the default EFP repository
        """
        self.assertFalse(is_default_player_repo(url))

    @override_settings(EMBER_EXP_PLAYER_REPO=CUSTOM_REPO)
    def test_reads_the_setting_at_call_time(self):
        """The default repo is env-configurable, so it can't be captured at import."""
        self.assertTrue(is_default_player_repo(CUSTOM_REPO))
        self.assertFalse(is_default_player_repo(DEFAULT_REPO))


TEST_TOKEN = "github_pat_test"
COMMITS_API_URL = f"https://api.github.com/repos/lookit/ember-lookit-frameplayer/commits/{SUPPORTED_SHA}"


@override_settings(GITHUB_API_TOKEN=TEST_TOKEN)
class GitHubApiGetTestCase(TestCase):
    def setUp(self):
        cache.clear()

    @patch("studies.helpers.requests.get")
    def test_sends_the_token(self, mock_get):
        github_api_get(COMMITS_API_URL)

        self.assertEqual(
            mock_get.call_args.kwargs["headers"]["Authorization"],
            f"Bearer {TEST_TOKEN}",
        )

    @override_settings(GITHUB_API_TOKEN="")
    @patch("studies.helpers.requests.get")
    def test_unauthenticated_without_a_token(self, mock_get):
        github_api_get(COMMITS_API_URL)

        mock_get.assert_called_once()
        self.assertNotIn("Authorization", mock_get.call_args.kwargs["headers"])

    @parameterized.expand(
        [
            ("github web page", f"{DEFAULT_REPO}/commit/{SUPPORTED_SHA}"),
            ("non github host", f"{NON_GITHUB_REPO}/commit/{SUPPORTED_SHA}"),
            ("lookalike host", "https://api.github.com.example.com/repos/a/b"),
            ("plain http", "http://api.github.com/repos/a/b"),
        ]
    )
    @patch("studies.helpers.requests.get")
    def test_refuses_urls_outside_the_github_api(self, _name, url, mock_get):
        """Repo URLs are the researcher's to set, and the token mustn't follow them."""
        with self.assertRaises(ValueError):
            github_api_get(url)

        mock_get.assert_not_called()

    @patch("studies.helpers.requests.get")
    def test_rejected_token_falls_back_to_unauthenticated(self, mock_get):
        ok_response = mock_commit_response(SUPPORTED_COMMIT_DATE)
        mock_get.side_effect = [mock_bad_credentials_response(), ok_response]

        with self.assertLogs("studies.helpers", level="ERROR") as logs:
            response = github_api_get(COMMITS_API_URL)

        self.assertIs(response, ok_response)
        self.assertEqual(mock_get.call_count, 2)
        self.assertNotIn("Authorization", mock_get.call_args.kwargs["headers"])
        self.assertIn("GITHUB_API_TOKEN", logs.output[0])
        self.assertIn("message='Bad credentials'", logs.output[0])
        self.assertNotIn(TEST_TOKEN, logs.output[0])

    @patch("studies.helpers.requests.get")
    def test_other_failures_are_returned_without_a_retry(self, mock_get):
        """Only a rejected token is retried. A rate limit is the caller's to report."""
        mock_get.return_value = mock_rate_limited_response()

        response = github_api_get(COMMITS_API_URL)

        self.assertEqual(response.status_code, HTTPStatus.TOO_MANY_REQUESTS)
        mock_get.assert_called_once()

    @parameterized.expand(
        [
            (
                "commit date check",
                lambda: get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA),
                mock_commit_response(SUPPORTED_COMMIT_DATE),
            ),
            (
                "latest version lookup",
                lambda: get_branch_head_sha(DEFAULT_REPO, "master"),
                mock_branch_response(),
            ),
            (
                "build",
                lambda: get_branch_sha(DEFAULT_REPO, "master"),
                mock_branch_response(),
            ),
        ]
    )
    @patch("studies.helpers.requests.get")
    def test_every_github_api_lookup_sends_the_token(
        self, _name, lookup, response, mock_get
    ):
        mock_get.return_value = response

        lookup()

        mock_get.assert_called_once()
        self.assertEqual(
            mock_get.call_args.kwargs["headers"]["Authorization"],
            f"Bearer {TEST_TOKEN}",
        )


class GetCommitDatetimeTestCase(TestCase):
    def setUp(self):
        # Commit dates are cached across calls, and these tests give the same SHA
        # different dates and failures.
        cache.clear()

    @patch("studies.helpers.requests.get")
    def test_returns_committer_date(self, mock_get):
        mock_get.return_value = mock_commit_response(SUPPORTED_COMMIT_DATE)

        commit_datetime, error = get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)

        self.assertEqual(commit_datetime, SUPPORTED_COMMIT_DATE)
        self.assertIsNone(error)

    @patch("studies.helpers.requests.get")
    def test_queries_the_commits_api_for_the_right_repo(self, mock_get):
        mock_get.return_value = mock_commit_response(SUPPORTED_COMMIT_DATE)

        get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)

        self.assertEqual(
            mock_get.call_args.args[0],
            f"https://api.github.com/repos/lookit/ember-lookit-frameplayer/commits/{SUPPORTED_SHA}",
        )

    @parameterized.expand([("unknown sha", 404), ("malformed sha", 422)])
    @patch("studies.helpers.requests.get")
    def test_missing_commit_is_the_researchers_to_fix(self, _name, status, mock_get):
        mock_get.return_value = Mock(ok=False, status_code=status)

        commit_datetime, error = get_commit_datetime(DEFAULT_REPO, "nonsense")

        self.assertIsNone(commit_datetime)
        self.assertEqual(error, "Frameplayer commit nonsense does not exist.")

    @patch("studies.helpers.requests.get")
    def test_rate_limited_fails_closed(self, mock_get):
        mock_get.return_value = Mock(ok=False, status_code=403)

        with self.assertLogs("studies.helpers", level="WARNING"):
            commit_datetime, error = get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)

        self.assertIsNone(commit_datetime)
        self.assertEqual(error, EFP_VERSION_UNVERIFIABLE)

    @patch("studies.helpers.requests.get")
    def test_unreachable_github_fails_closed(self, mock_get):
        mock_get.side_effect = requests.exceptions.ConnectionError

        with self.assertLogs("studies.helpers", level="WARNING"):
            commit_datetime, error = get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)

        self.assertIsNone(commit_datetime)
        self.assertEqual(error, EFP_VERSION_UNVERIFIABLE)

    @parameterized.expand(
        [
            ("missing keys", {"unexpected": "shape"}),
            ("unparseable date", {"commit": {"committer": {"date": "not a date"}}}),
            ("not a dict", []),
        ]
    )
    @patch("studies.helpers.requests.get")
    def test_unexpected_response_fails_closed(self, _name, payload, mock_get):
        mock_get.return_value = Mock(
            ok=True, status_code=HTTPStatus.OK, json=Mock(return_value=payload)
        )

        with self.assertLogs("studies.helpers", level="WARNING"):
            commit_datetime, error = get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)

        self.assertIsNone(commit_datetime)
        self.assertEqual(error, EFP_VERSION_UNVERIFIABLE)

    @patch("studies.helpers.requests.get")
    def test_rate_limit_log_carries_githubs_message_and_headers(self, mock_get):
        """These are what tell the hourly quota apart from GitHub's other limits."""
        mock_get.return_value = mock_rate_limited_response()

        with self.assertLogs("studies.helpers", level="WARNING") as logs:
            get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)

        [log_line] = logs.output
        self.assertIn(
            f"GitHub returned 429 when checking commit {SUPPORTED_SHA}.", log_line
        )
        self.assertIn("message='You have exceeded a secondary rate limit.'", log_line)
        self.assertIn("x-ratelimit-remaining=58", log_line)
        self.assertIn("x-ratelimit-reset=1796253154", log_line)
        self.assertIn("retry-after=60", log_line)
        self.assertIn("x-github-request-id=ABCD:1234", log_line)

    @patch("studies.helpers.requests.get")
    def test_error_log_survives_a_non_json_body(self, mock_get):
        """A proxy's HTML error page still gets the status logged, with no message."""
        mock_get.return_value = Mock(
            ok=False,
            status_code=HTTPStatus.BAD_GATEWAY,
            json=Mock(side_effect=requests.exceptions.JSONDecodeError("", "", 0)),
            headers={},
        )

        with self.assertLogs("studies.helpers", level="WARNING") as logs:
            commit_datetime, error = get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)

        self.assertEqual(error, EFP_VERSION_UNVERIFIABLE)
        [log_line] = logs.output
        self.assertIn("GitHub returned 502", log_line)
        self.assertIn("message=None", log_line)

    @patch("studies.helpers.requests.get")
    def test_unreachable_log_names_the_exception(self, mock_get):
        """A timeout, a refused connection and a DNS failure need different fixes."""
        mock_get.side_effect = requests.exceptions.ConnectTimeout("connect timed out")

        with self.assertLogs("studies.helpers", level="WARNING") as logs:
            get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)

        [log_line] = logs.output
        self.assertIn("ConnectTimeout", log_line)
        self.assertIn("connect timed out", log_line)

    @patch("studies.helpers.requests.get")
    def test_caches_the_date_after_a_successful_lookup(self, mock_get):
        mock_get.return_value = mock_commit_response(SUPPORTED_COMMIT_DATE)

        first = get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)
        second = get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)

        self.assertEqual(first, (SUPPORTED_COMMIT_DATE, None))
        self.assertEqual(second, (SUPPORTED_COMMIT_DATE, None))
        mock_get.assert_called_once()

    @patch("studies.helpers.requests.get")
    def test_cache_is_keyed_by_sha(self, mock_get):
        mock_get.side_effect = [
            mock_commit_response(SUPPORTED_COMMIT_DATE),
            mock_commit_response(DEPRECATED_COMMIT_DATE),
        ]

        supported, _ = get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)
        deprecated, _ = get_commit_datetime(DEFAULT_REPO, DEPRECATED_SHA)

        self.assertEqual(supported, SUPPORTED_COMMIT_DATE)
        self.assertEqual(deprecated, DEPRECATED_COMMIT_DATE)
        self.assertEqual(mock_get.call_count, 2)

    @patch("studies.helpers.requests.get")
    def test_cache_is_keyed_by_repo(self, mock_get):
        """A fork can carry the same SHA, and its date comes from its own repo."""
        mock_get.side_effect = [
            mock_commit_response(SUPPORTED_COMMIT_DATE),
            mock_commit_response(DEPRECATED_COMMIT_DATE),
        ]

        get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)
        fork_date, _ = get_commit_datetime(CUSTOM_REPO, SUPPORTED_SHA)

        self.assertEqual(fork_date, DEPRECATED_COMMIT_DATE)
        self.assertEqual(mock_get.call_count, 2)

    @parameterized.expand(
        [
            ("rate limited", mock_rate_limited_response()),
            ("unknown sha", Mock(ok=False, status_code=HTTPStatus.NOT_FOUND)),
            ("unreachable", requests.exceptions.ConnectionError()),
            (
                "unexpected response",
                Mock(ok=True, status_code=HTTPStatus.OK, json=Mock(return_value={})),
            ),
        ]
    )
    @patch("studies.helpers.logger")
    @patch("studies.helpers.requests.get")
    def test_failures_are_not_cached(self, _name, first_outcome, mock_get, _logger):
        """A retry has to go back to GitHub, or one bad moment would stick for good.

        An unknown SHA isn't cached either, since it may just not be pushed yet.
        """
        mock_get.side_effect = [
            first_outcome,
            mock_commit_response(SUPPORTED_COMMIT_DATE),
        ]

        first_datetime, first_error = get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)
        retry = get_commit_datetime(DEFAULT_REPO, SUPPORTED_SHA)

        self.assertIsNone(first_datetime)
        self.assertIsNotNone(first_error)
        self.assertEqual(retry, (SUPPORTED_COMMIT_DATE, None))
        self.assertEqual(mock_get.call_count, 2)


class GetBranchHeadShaTestCase(TestCase):
    @patch("studies.helpers.requests.get")
    def test_returns_the_sha_the_branch_points_at(self, mock_get):
        mock_get.return_value = Mock(
            ok=True,
            status_code=HTTPStatus.OK,
            json=Mock(return_value={"object": {"sha": HEAD_SHA}}),
        )

        sha, error = get_branch_head_sha(DEFAULT_REPO, "master")

        self.assertEqual(sha, HEAD_SHA)
        self.assertIsNone(error)
        self.assertEqual(
            mock_get.call_args.args[0],
            "https://api.github.com/repos/lookit/ember-lookit-frameplayer/git/refs/heads/master",
        )

    @patch("studies.helpers.requests.get")
    def test_non_github_repo_is_told_to_pin_a_sha(self, mock_get):
        """Retrying can't help here, so the message must not suggest it."""
        sha, error = get_branch_head_sha(NON_GITHUB_REPO, "master")

        self.assertIsNone(sha)
        self.assertEqual(error, EFP_LATEST_VERSION_NOT_ON_GITHUB)
        mock_get.assert_not_called()

    @patch("studies.helpers.requests.get")
    def test_unreachable_github_is_recoverable(self, mock_get):
        mock_get.side_effect = requests.exceptions.Timeout

        with self.assertLogs("studies.helpers", level="WARNING"):
            sha, error = get_branch_head_sha(DEFAULT_REPO, "master")

        self.assertIsNone(sha)
        self.assertEqual(error, EFP_LATEST_VERSION_UNRESOLVABLE)

    @patch("studies.helpers.requests.get")
    def test_unknown_branch_is_recoverable(self, mock_get):
        mock_get.return_value = Mock(ok=False, status_code=404)

        with self.assertLogs("studies.helpers", level="WARNING"):
            sha, error = get_branch_head_sha(DEFAULT_REPO, "no-such-branch")

        self.assertIsNone(sha)
        self.assertEqual(error, EFP_LATEST_VERSION_UNRESOLVABLE)

    @patch("studies.helpers.requests.get")
    def test_rate_limit_log_carries_githubs_message_and_headers(self, mock_get):
        mock_get.return_value = mock_rate_limited_response()

        with self.assertLogs("studies.helpers", level="WARNING") as logs:
            sha, error = get_branch_head_sha(DEFAULT_REPO, "master")

        self.assertEqual(error, EFP_LATEST_VERSION_UNRESOLVABLE)
        [log_line] = logs.output
        self.assertIn("GitHub returned 429 when resolving branch master.", log_line)
        self.assertIn("message='You have exceeded a secondary rate limit.'", log_line)
        self.assertIn("x-ratelimit-remaining=58", log_line)

    @patch("studies.helpers.requests.get")
    def test_unexpected_response_is_recoverable(self, mock_get):
        mock_get.return_value = Mock(
            ok=True,
            status_code=HTTPStatus.OK,
            json=Mock(return_value={"unexpected": "shape"}),
        )

        with self.assertLogs("studies.helpers", level="WARNING"):
            sha, error = get_branch_head_sha(DEFAULT_REPO, "master")

        self.assertIsNone(sha)
        self.assertEqual(error, EFP_LATEST_VERSION_UNRESOLVABLE)


@override_settings(EMBER_EXP_PLAYER_REPO=DEFAULT_REPO)
class EFPRunnerVersionErrorTestCase(TestCase):
    def setUp(self):
        # Commit dates are cached across calls, and these tests give the same SHA
        # different dates.
        cache.clear()

    @patch("studies.helpers.requests.get")
    def test_commit_before_the_cutoff_is_rejected(self, mock_get):
        mock_get.return_value = mock_commit_response(DEPRECATED_COMMIT_DATE)

        error = efp_runner_version_error(DEFAULT_REPO, DEPRECATED_SHA)

        self.assertIsNotNone(error)
        self.assertIn(DEPRECATED_SHA[:7], error)
        self.assertIn(f"{DEPRECATED_COMMIT_DATE:%B %-d, %Y}", error)
        self.assertIn(f"{EFP_MINIMUM_COMMIT_DATE:%B %-d, %Y}", error)

    @patch("studies.helpers.requests.get")
    def test_deprecation_message_offers_clearing_the_field(self, mock_get):
        """The blank-means-latest behavior is the easiest fix, so it has to be advertised.

        This is coupled to EFPForm.clean_last_known_player_sha resolving a blank SHA
        to branch HEAD - if that ever changes, this message needs to change too.
        """
        mock_get.return_value = mock_commit_response(DEPRECATED_COMMIT_DATE)

        error = efp_runner_version_error(DEFAULT_REPO, DEPRECATED_SHA)

        self.assertIn("clear the experiment runner version field", error)

    @patch("studies.helpers.requests.get")
    def test_commit_after_the_cutoff_is_allowed(self, mock_get):
        mock_get.return_value = mock_commit_response(SUPPORTED_COMMIT_DATE)

        self.assertIsNone(efp_runner_version_error(DEFAULT_REPO, SUPPORTED_SHA))

    @patch("studies.helpers.requests.get")
    def test_commit_exactly_on_the_cutoff_is_allowed(self, mock_get):
        """The cutoff is the oldest supported date, not the newest unsupported one."""
        mock_get.return_value = mock_commit_response(EFP_MINIMUM_COMMIT_DATE)

        self.assertIsNone(efp_runner_version_error(DEFAULT_REPO, DEPRECATED_SHA))

    @parameterized.expand([("blank", ""), ("none", None)])
    @patch("studies.helpers.requests.get")
    def test_unpinned_version_is_allowed(self, _name, sha, mock_get):
        """Nothing pinned means the build resolves branch HEAD, which can't be stale."""
        self.assertIsNone(efp_runner_version_error(DEFAULT_REPO, sha))
        mock_get.assert_not_called()

    @parameterized.expand(
        [("github fork", CUSTOM_REPO), ("hosted elsewhere", NON_GITHUB_REPO)]
    )
    @patch("studies.helpers.requests.get")
    def test_custom_repos_are_exempt(self, _name, repo_url, mock_get):
        """We only deprecate versions of our own repo."""
        self.assertIsNone(efp_runner_version_error(repo_url, DEPRECATED_SHA))
        mock_get.assert_not_called()

    @patch("studies.helpers.requests.get")
    def test_github_failure_fails_closed(self, mock_get):
        mock_get.side_effect = requests.exceptions.ConnectionError

        with self.assertLogs("studies.helpers", level="WARNING"):
            error = efp_runner_version_error(DEFAULT_REPO, SUPPORTED_SHA)

        self.assertEqual(error, EFP_VERSION_UNVERIFIABLE)


# Before the accounting cutover, so the study-credit gate doesn't refuse these submissions; the
# gate has its own tests in accounting.tests.test_study_credits.
@override_settings(
    EMBER_EXP_PLAYER_REPO=DEFAULT_REPO, ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME
)
class StudyEFPRunnerVersionTestCase(TestCase):
    """Study.get_efp_runner_version_error and the state transitions that use it."""

    def setUp(self):
        self.lab = Lab.objects.create(
            name="EFP Version Lab", institution="Test", contact_email="test@test.com"
        )

    def create_study(self, metadata, study_type=None, **kwargs):
        return Study.objects.create(
            name="EFP Version Study",
            lab=self.lab,
            study_type=study_type or StudyType.get_ember_frame_player(),
            metadata=metadata,
            **kwargs,
        )

    @patch("studies.models.efp_runner_version_error")
    def test_passes_the_studys_pinned_version_through(self, mock_error):
        """The metadata values are forwarded as-is; the helper owns the verdict."""
        # study.get_efp_runner_version_error:
        # - Reads player_repo_url and last_known_player_sha out of metadata and passes them to the
        # efp_runner_version_error helper in that order.
        # - Returns the helper's verdict (None) unchanged rather than deciding anything itself
        mock_error.return_value = None
        study = self.create_study(
            {"player_repo_url": CUSTOM_REPO, "last_known_player_sha": DEPRECATED_SHA}
        )

        self.assertIsNone(study.get_efp_runner_version_error())
        mock_error.assert_called_once_with(CUSTOM_REPO, DEPRECATED_SHA)

    @patch("studies.models.efp_runner_version_error")
    def test_returns_the_message_unchanged(self, mock_error):
        mock_error.return_value = "version too old"
        study = self.create_study(
            {"player_repo_url": DEFAULT_REPO, "last_known_player_sha": DEPRECATED_SHA}
        )

        self.assertEqual(study.get_efp_runner_version_error(), "version too old")

    @parameterized.expand(
        [
            ("key absent", {"last_known_player_sha": DEPRECATED_SHA}),
            (
                "key present but null",
                {"player_repo_url": None, "last_known_player_sha": DEPRECATED_SHA},
            ),
            ("no metadata at all", {}),
        ]
    )
    @patch("studies.models.efp_runner_version_error")
    def test_missing_repo_url_falls_back_to_the_default_repo(
        self, _name, metadata, mock_error
    ):
        """A null URL must not silently exempt the study as if it were a custom fork."""
        # Instead, it falls back to the default repo URL.
        mock_error.return_value = None
        study = self.create_study(metadata)

        study.get_efp_runner_version_error()

        self.assertEqual(mock_error.call_args.args[0], DEFAULT_REPO)

    @patch("studies.models.efp_runner_version_error")
    def test_non_efp_studies_are_exempt(self, mock_error):
        study = self.create_study(
            {"url": "https://mit.edu"}, study_type=StudyType.get_external()
        )

        self.assertIsNone(study.get_efp_runner_version_error())
        mock_error.assert_not_called()

    @parameterized.expand(
        [
            ("submit", "created", "submit"),
            ("resubmit after rejection", "rejected", "resubmit"),
            ("resubmit after retraction", "retracted", "resubmit"),
            ("activate", "approved", "activate"),
            ("activate after pause", "paused", "activate"),
        ]
    )
    @patch("studies.models.efp_runner_version_error")
    def test_transition_blocked_by_deprecated_version(
        self, _name, state, trigger, mock_error
    ):
        mock_error.return_value = "version too old"
        study = self.create_study(
            {"player_repo_url": DEFAULT_REPO, "last_known_player_sha": DEPRECATED_SHA},
            built=True,
        )
        study.state = state
        study.save()

        with self.assertRaises(RuntimeError) as ctx:
            getattr(study, trigger)()

        # Indirect test for check_efp_runner_version workflow callback
        self.assertEqual(
            str(ctx.exception),
            f'Cannot {trigger} the study "{study.name}" ({study.id}): version too old',
        )
        study.refresh_from_db()
        self.assertEqual(study.state, state, "State changed despite the check failing")

    @parameterized.expand(
        [
            ("submit", "created", "submit", "notify_administrators_of_submission"),
            ("resubmit", "rejected", "resubmit", "notify_administrators_of_submission"),
            ("activate", "approved", "activate", "notify_administrators_of_activation"),
        ]
    )
    @patch("studies.models.efp_runner_version_error")
    def test_transition_allowed_by_supported_version(
        self, _name, state, trigger, notify, mock_error
    ):
        mock_error.return_value = None
        study = self.create_study(
            {"player_repo_url": DEFAULT_REPO, "last_known_player_sha": SUPPORTED_SHA},
            built=True,
        )
        study.state = state
        study.save()

        # No request user in this context, so the notification callback can't run.
        with patch.object(study, notify):
            getattr(study, trigger)()

        study.refresh_from_db()
        self.assertEqual(study.state, "submitted" if "submit" in trigger else "active")

    @parameterized.expand([("reject", "submitted"), ("archive", "created")])
    @patch("studies.models.efp_runner_version_error")
    def test_ungated_transitions_ignore_the_version(self, trigger, state, mock_error):
        """Only submit/resubmit/activate are gated - a study can always be shut down."""
        mock_error.return_value = "version too old"
        study = self.create_study(
            {"player_repo_url": DEFAULT_REPO, "last_known_player_sha": DEPRECATED_SHA}
        )
        study.state = state
        study.save()

        with patch.object(study, "notify_submitter_of_rejection"):
            getattr(study, trigger)()

        study.refresh_from_db()
        self.assertNotEqual(study.state, state)
